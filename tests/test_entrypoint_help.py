import pytest

from roon_companion import __main__ as entry


@pytest.mark.parametrize(("args", "code"), [(["--help"], 0), (["unknown-command"], 2)])
def test_argument_errors_and_help_never_start_server(args, code, monkeypatch, capsys):
    monkeypatch.setattr(entry.uvicorn, "run", lambda *a, **kw: pytest.fail("CLI help started the server"))
    with pytest.raises(SystemExit) as exc:
        entry.main(args)
    assert exc.value.code == code
    captured = capsys.readouterr()
    assert "scan-hall" in captured.out + captured.err
