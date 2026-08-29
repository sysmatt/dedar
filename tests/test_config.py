from dedar.config import Config


def test_defaults_when_no_config_file(tmp_path):
    cfg = Config.load(tmp_path)
    assert cfg.chunk_avg_size == 8192
    assert cfg.shard_bucket_max_size == 256 * 1024 * 1024


def test_repo_toml_overrides_defaults(tmp_path):
    (tmp_path / "dedar.toml").write_text(
        "chunk_avg_size = 4096\nmax_open_shard_files = 8\n"
    )
    cfg = Config.load(tmp_path)
    assert cfg.chunk_avg_size == 4096
    assert cfg.max_open_shard_files == 8
    # Untouched keys keep their defaults.
    assert cfg.shard_bucket_max_size == 256 * 1024 * 1024


def test_unknown_keys_in_toml_are_ignored(tmp_path):
    (tmp_path / "dedar.toml").write_text("not_a_real_setting = 123\n")
    cfg = Config.load(tmp_path)  # should not raise
    assert cfg.chunk_avg_size == 8192
