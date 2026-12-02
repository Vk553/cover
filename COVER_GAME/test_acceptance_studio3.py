"""Supervisor acceptance tests, part 47 (Studio: pending items, merged overrides, strict builds).

Do not edit. After "shorten" the items wait for a new translation: the review must say so, the
overrides must be saved by merging (only the rows a person changed), and a build must accept an
override as a translation while a strict build still refuses what has none.
"""
import hashlib
import json
import re
import struct
import urllib.error
import urllib.request
import zlib
from pathlib import Path

import pytest

from autoarabize.studio import create_server
from autoarabize.unreal.locres import parse_locres
from autoarabize.unreal.pak import MAGIC, PakFile

AR_PREFIX = "\u062a\u0631\u062c\u0645\u0629"
PATCH = Path("Game/Content/Paks/Game-WindowsNoEditor_P.pak")
LOCALIZATION = "Game/Content/Localization/Game"


def fs(text):
    if text.isascii():
        raw = text.encode("ascii") + b"\x00"
        return struct.pack("<i", len(raw)) + raw
    raw = text.encode("utf-16-le") + b"\x00\x00"
    return struct.pack("<i", -(len(raw) // 2)) + raw


def make_uasset(names):
    head = struct.pack("<ii", -1641380927, -7) + struct.pack("<i", 0)
    head += struct.pack("<ii", 517, 0) + struct.pack("<i", 0) + struct.pack("<i", 0)
    head += fs("None") + struct.pack("<I", 0)
    head += struct.pack("<ii", len(names), len(head) + 8)
    return head + b"".join(fs(n) + b"\x00\x00\x00\x00" for n in names)


def text_prop(namespace, key, source):
    value = struct.pack("<I", 0) + struct.pack("<b", 0)
    value += fs(namespace) + fs(key) + fs(source)
    head = struct.pack("<ii", 2, 0) + struct.pack("<ii", 1, 0)
    return head + struct.pack("<iiB", len(value), 0, 0) + value


def pak_v8(files, compress=False, names=("Zlib", "", "", "", "")):
    data, index = b"", b""
    for name, payload in files.items():
        offset = len(data)
        digest = hashlib.sha1(payload).digest()
        if compress:
            comp = zlib.compress(payload)
            header = 48 + 4 + 16 + 5
            body = digest + struct.pack("<i", 1) + struct.pack("<qq", header, header + len(comp))
            body += b"\x00" + struct.pack("<I", 65536)
            data += struct.pack("<qqqI", 0, len(comp), len(payload), 1) + body + comp
            index += fs(name) + struct.pack("<qqqI", offset, len(comp), len(payload), 1) + body
        else:
            tail = digest + b"\x00" + struct.pack("<I", 0)
            data += struct.pack("<qqqI", 0, len(payload), len(payload), 0) + tail + payload
            index += fs(name) + struct.pack("<qqqI", offset, len(payload), len(payload), 0) + tail
    index = fs("../../../") + struct.pack("<i", len(files)) + index
    footer = b"\x00" * 16 + b"\x00" + MAGIC
    footer += struct.pack("<iqq", 8, len(data), len(index)) + hashlib.sha1(index).digest()
    footer += b"".join(n.encode().ljust(32, b"\x00") for n in names)
    return data + index + footer


def ui_files(texts):
    prop_names = ["None", "TextProperty", "Text"]
    body = b"x" + b"".join(text_prop(*t) for t in texts)
    return {
        "Engine/Content/Localization/Engine/Engine.locmeta":
            bytes(range(16)) + b"\x01" + fs("en") + fs("en/Engine.locres")
            + struct.pack("<i", 1) + fs("en"),
        "Game/Content/UI/Menu.uasset": make_uasset(prop_names),
        "Game/Content/UI/Menu.uexp": body,
    }


def make_game(root, pak_bytes, extra_paks=()):
    paks = root / "Game" / "Content" / "Paks"
    paks.mkdir(parents=True)
    (root / "Game.exe").write_bytes(b"exe")
    (paks / "Game-WindowsNoEditor.pak").write_bytes(pak_bytes)
    for relative, blob in extra_paks:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(blob)
    return root


LONG_QUIT = " ".join([
    "\u062e\u0631\u0648\u062c",
    "\u0645\u0646",
    "\u0627\u0644\u0644\u0639\u0628\u0629",
    "\u0628\u0634\u0643\u0644",
    "\u0643\u0627\u0645\u0644",
    "\u0648\u0646\u0647\u0627\u0626\u064a",
    "\u0627\u0644\u0622\u0646",
])
LONG_BACK = " ".join([
    "\u0627\u0644\u0639\u0648\u062f\u0629",
    "\u0625\u0644\u0649",
    "\u0627\u0644\u0642\u0627\u0626\u0645\u0629",
    "\u0627\u0644\u0631\u0626\u064a\u0633\u064a\u0629",
    "\u0644\u0644\u0639\u0628\u0629",
    "\u0628\u0639\u062f",
    "\u0627\u0644\u0627\u0646\u062a\u0647\u0627\u0621",
    "\u0645\u0646",
    "\u0627\u0644\u0645\u0631\u062d\u0644\u0629",
])
PLAY = "\u0644\u0639\u0628"
SHORT_QUIT = "\u062e\u0631\u0648\u062c"
SHORT_BACK = "\u0627\u0644\u0642\u0627\u0626\u0645\u0629"
TEXTS = [("", "K1", "Quit Game"), ("", "K2", "Play"), ("", "K3", "Back to Main Menu")]
LONG = {"Quit Game": LONG_QUIT, "Play": PLAY, "Back to Main Menu": LONG_BACK}
SHORT = {"Quit Game": SHORT_QUIT, "Play": PLAY, "Back to Main Menu": SHORT_BACK}
HEADER = r"^=== \d+ ===[^\n]*\n.*?(?=^=== \d+ ===|\Z)"


HEADER_RE = re.compile(r"^=== (\d+) ===[^\n]*\n.*?(?=^=== \d+ ===|\Z)", re.M | re.S)


@pytest.fixture
def studio(tmp_path):
    server = create_server(tmp_path / "workspace")
    server.start()
    yield server
    server.shutdown()


def call(server, method, path, body=None, token=True, host=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(server.url + path, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("X-Studio-Token", server.token)
    if host:
        request.add_header("Host", host)
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        raw = error.read().decode("utf-8")
        return error.code, json.loads(raw) if raw else None


def reply_for(request_text, replies):
    body = request_text.split("=== BEGIN ITEMS ===\n", 1)[1].split("=== END ITEMS ===", 1)[0]
    lines = []
    for match in HEADER_RE.finditer(body):
        block = match.group(0)
        source = block.split("\n", 1)[1].strip()
        lines.append(f"=== {match.group(1)} ===\n{replies[source]}")
    return "\n".join(lines) + "\n=== END ===\n"


def ar_texts(out):
    with PakFile.open(out / PATCH) as pak:
        data = pak.read(f"{LOCALIZATION}/ar/Game.locres")
    return {entry.key: entry.text for entry in parse_locres(data).entries}


def translate_over_http(server, project, replies):
    for _ in range(10):
        status, data = call(server, "POST", "/api/next", {"project": project})
        assert status == 200 and data["ok"], data
        if data["request"] is None:
            return
        reply = reply_for(data["request"], replies)
        status, data = call(server, "POST", "/api/ingest", {"project": project, "reply": reply})
        assert status == 200 and data["ok"] and data["accepted"] >= 1, data
    raise AssertionError("the cycle did not finish")


def prepare_over_http(server, tmp_path, project="demo", texts=None):
    game = make_game(tmp_path / f"game_{project}", pak_v8(ui_files(texts or TEXTS)))
    status, data = call(server, "POST", "/api/prepare",
                        {"game_path": str(game), "project": project})
    assert status == 200 and data["ok"], data
    return game, data


def shortened_project(studio, tmp_path, project="demo"):
    prepare_over_http(studio, tmp_path, project=project)
    translate_over_http(studio, project, LONG)
    status, data = call(studio, "POST", "/api/shorten", {"project": project})
    assert status == 200 and data["ok"] and data["requeued"] == 2, data


def test_review_marks_pending_and_overridden_items(studio, tmp_path):
    shortened_project(studio, tmp_path)
    status, data = call(studio, "GET", "/api/review?project=demo")
    assert status == 200 and data["ok"]
    items = {item["source"]: item for item in data["items"]}
    quit_item = items["Quit Game"]
    assert quit_item["pending"] is True and quit_item["overridden"] is False
    assert quit_item["translation"] == "" and quit_item["length"] == 0
    assert quit_item["over"] is False
    assert items["Play"]["pending"] is False and items["Play"]["translation"] == PLAY
    status, data = call(studio, "POST", "/api/overrides",
                        {"project": "demo", "overrides": {"Quit Game": SHORT_QUIT}})
    assert status == 200 and data["ok"]
    status, data = call(studio, "GET", "/api/review?project=demo")
    quit_item = {item["source"]: item for item in data["items"]}["Quit Game"]
    assert quit_item["translation"] == SHORT_QUIT and quit_item["overridden"] is True
    assert quit_item["pending"] is True and quit_item["over"] is False


def test_overrides_are_merged_unless_the_whole_file_is_replaced(studio, tmp_path):
    prepare_over_http(studio, tmp_path)
    first = {"Quit Game": SHORT_QUIT, "Back to Main Menu": SHORT_BACK}
    status, data = call(studio, "POST", "/api/overrides", {"project": "demo", "overrides": first})
    assert status == 200 and data["saved"] == 2
    status, data = call(studio, "POST", "/api/overrides",
                        {"project": "demo", "overrides": {"Play": PLAY}})
    assert status == 200 and data["saved"] == 3
    saved = tmp_path / "workspace" / "demo" / "overrides.json"
    assert json.loads(saved.read_text(encoding="utf-8")) == {**first, "Play": PLAY}
    status, data = call(studio, "POST", "/api/overrides",
                        {"project": "demo", "overrides": {"Play": PLAY}, "replace": True})
    assert status == 200 and data["saved"] == 1
    assert json.loads(saved.read_text(encoding="utf-8")) == {"Play": PLAY}


def test_a_build_accepts_overrides_as_translations_and_strict_still_refuses_the_rest(
        studio, tmp_path):
    shortened_project(studio, tmp_path, "demo")
    values = {"Quit Game": SHORT_QUIT, "Back to Main Menu": SHORT_BACK}
    status, data = call(studio, "POST", "/api/overrides", {"project": "demo", "overrides": values})
    assert status == 200 and data["ok"]
    status, data = call(studio, "POST", "/api/build", {"project": "demo"})
    assert status == 200 and data["ok"], data
    assert ar_texts(tmp_path / "workspace" / "demo") == {
        "K1": SHORT_QUIT, "K2": PLAY, "K3": SHORT_BACK}
    shortened_project(studio, tmp_path, "demo2")
    status, data = call(studio, "POST", "/api/build", {"project": "demo2"})
    assert status == 400 and data["ok"] is False and "untranslated" in data["error"].lower()
    assert not list((tmp_path / "workspace" / "demo2").rglob("*_P.pak"))
    status, data = call(studio, "POST", "/api/build", {"project": "demo2", "strict": False})
    assert status == 200 and data["ok"], data
    assert any(name.endswith("_P.pak") for name in data["files"])


def test_the_page_lets_the_browser_choose_the_direction_of_each_source_text(studio):
    request = urllib.request.Request(studio.url + "/")
    with urllib.request.urlopen(request, timeout=30) as response:
        html = response.read().decode("utf-8")
    assert 'dir="auto"' in html
    assert "strict" in html
