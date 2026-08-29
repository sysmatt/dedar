import pytest

from dedar.cli import build_parser, main


def test_hash_check_defaults_true_and_no_hash_check_flag_disables_it():
    parser = build_parser()
    args = parser.parse_args(["create", "-d", "x", "-f", "y"])
    assert args.hash_check is True

    args = parser.parse_args(["create", "-d", "x", "-f", "y", "--no-hash-check"])
    assert args.hash_check is False


def test_create_shows_clean_error_when_receipt_exists(tmp_path, capsys):
    repo = tmp_path / "repo"
    receipt = tmp_path / "receipt.gz"
    receipt.write_bytes(b"not empty")  # something already at the receipt path
    src = tmp_path / "input.bin"
    src.write_bytes(b"hello world")

    exit_code = main(["create", "-d", str(repo), "-f", str(receipt), str(src)])

    assert exit_code == 1
    err = capsys.readouterr().err
    assert "dedar: error:" in err
    assert "already exists" in err
    assert "Traceback" not in err


def test_debug_flag_reraises_instead_of_printing_clean_error(tmp_path):
    repo = tmp_path / "repo"
    receipt = tmp_path / "receipt.gz"
    receipt.write_bytes(b"not empty")
    src = tmp_path / "input.bin"
    src.write_bytes(b"hello world")

    with pytest.raises(FileExistsError):
        main(["-D", "create", "-d", str(repo), "-f", str(receipt), str(src)])


def test_extract_shows_clean_error_when_receipt_missing(tmp_path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    missing_receipt = tmp_path / "nope.gz"

    exit_code = main(["extract", "-d", str(repo), "-f", str(missing_receipt)])

    assert exit_code == 1
    err = capsys.readouterr().err
    assert "dedar: error:" in err
    assert "not found" in err
    assert "Traceback" not in err


def test_malformed_config_shows_clean_error(tmp_path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "dedar.toml").write_text("this is not [valid toml")
    receipt = tmp_path / "receipt.gz"
    src = tmp_path / "input.bin"
    src.write_bytes(b"hello world")

    exit_code = main(["create", "-d", str(repo), "-f", str(receipt), str(src)])

    assert exit_code == 1
    err = capsys.readouterr().err
    assert "dedar: error:" in err
    assert "Malformed config file" in err
    assert "Traceback" not in err


def test_successful_create_extract_still_returns_zero(tmp_path, capsys):
    repo = tmp_path / "repo"
    receipt = tmp_path / "receipt.gz"
    src = tmp_path / "input.bin"
    src.write_bytes(b"hello world" * 100)

    assert main(["create", "-d", str(repo), "-f", str(receipt), str(src)]) == 0
    assert main(["extract", "-d", str(repo), "-f", str(receipt)]) == 0


def test_create_generate_extractor_writes_both_receipt_and_script(tmp_path, capsys):
    repo = tmp_path / "repo"
    receipt = tmp_path / "receipt.gz"
    src = tmp_path / "input.bin"
    src.write_bytes(b"hello world" * 100)
    script = tmp_path / "stub.py"

    exit_code = main(
        [
            "create",
            "-d", str(repo),
            "-f", str(receipt),
            "--generate-extractor", str(script),
            str(src),
        ]
    )

    assert exit_code == 0
    assert receipt.exists()  # the flag is additive, not a replacement for create
    assert script.exists()
    assert "Wrote standalone extractor" in capsys.readouterr().err
