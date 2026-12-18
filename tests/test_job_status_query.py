from snakemake_executor_plugin_slurm.job_status_query import is_query_tool_available


def test_is_query_tool_available_uses_shutil_which(monkeypatch):
    seen = []

    def _fake_which(name):
        seen.append(name)
        return "/usr/bin/sacct" if name == "sacct" else None

    monkeypatch.setattr(
        "snakemake_executor_plugin_slurm.job_status_query.shutil.which",
        _fake_which,
    )

    assert is_query_tool_available("sacct") is True
    assert is_query_tool_available("squeue") is False
    assert seen == ["sacct", "squeue"]
