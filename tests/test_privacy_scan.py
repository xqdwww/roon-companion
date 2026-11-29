import importlib.util
from pathlib import Path


def scanner():
    script = Path(__file__).parents[1] / "tools" / "privacy_scan.py"
    spec = importlib.util.spec_from_file_location("privacy_scan", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_private_path_and_binary_are_blocked():
    scan = scanner()
    private_path = b'root = "/' + b'Users/example/Music"'
    assert scan.inspect("src/example.py", private_path)
    assert scan.inspect("artwork.jpg", b"image")
    assert scan.inspect("src/module.py", b"\x00\x01")
    assert scan.inspect(".env", b"ACCESS_TOKEN=synthetic_secret_value_12345")
    assert scan.inspect("state/cache.txt", b"synthetic")


def test_synthetic_public_text_is_allowed():
    scan = scanner()
    assert scan.inspect("README.md", b"A local Roon companion") == []


def test_curated_docs_screenshots_only_allow_clean_pngs():
    scan = scanner()
    valid_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
    assert scan.inspect("docs/screenshots/demo.png", valid_png) == []
    assert scan.inspect("history:docs/screenshots/demo.png", valid_png) == []
    # Non-PNG bytes or PNGs outside docs/screenshots/ must still fail closed
    assert scan.inspect("docs/screenshots/fake.png", b"not-a-png\x00")
    assert scan.inspect("docs/screenshots/nested/demo.png", valid_png)
    assert scan.inspect("src/demo.png", valid_png)
    assert scan.inspect("docs/screenshots/demo.jpg", b"\xff\xd8\xff\xe0\x00")
