import asyncio
import json

from src import utils


def _record(item_id: str, *, link: str | None = None) -> dict:
    return {
        "商品信息": {
            "商品ID": item_id,
            "商品标题": f"测试商品 {item_id}",
            "商品链接": link or f"https://www.goofish.com/item?id={item_id}",
        }
    }


def _configure_jsonl_output(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GOOFISH_OWNER_ID", raising=False)
    monkeypatch.setattr(utils, "get_portable_runtime_paths", lambda: None)
    utils._JSONL_DEDUP_INDEX_CACHE.clear()


def test_extract_item_id_from_link_when_record_id_is_missing():
    record = _record("未知", link="https://www.goofish.com/item?itemId=123456789&spm=x")

    assert utils.extract_result_product_item_id(record) == "123456789"
    assert utils.build_result_dedup_item_id(record) == "123456789"


def test_save_to_jsonl_reloads_history_and_skips_same_product(tmp_path, monkeypatch):
    _configure_jsonl_output(tmp_path, monkeypatch)

    first = asyncio.run(utils.save_to_jsonl(_record("123456789"), "mardi卫衣", return_meta=True))
    utils._JSONL_DEDUP_INDEX_CACHE.clear()  # Simulate a process restart.
    second = asyncio.run(
        utils.save_to_jsonl(
            _record("123456789", link="https://www.goofish.com/item?id=123456789&from=search"),
            "mardi卫衣",
            return_meta=True,
        )
    )

    result_file = tmp_path / "jsonl" / "mardi卫衣_full_data.jsonl"
    rows = [json.loads(line) for line in result_file.read_text(encoding="utf-8").splitlines()]
    assert first["created"] is True
    assert second["duplicate"] is True
    assert len(rows) == 1


def test_concurrent_jsonl_saves_write_one_row_per_product(tmp_path, monkeypatch):
    _configure_jsonl_output(tmp_path, monkeypatch)

    async def save_concurrently():
        return await asyncio.gather(
            *[
                utils.save_to_jsonl(_record("987654321"), "mardi卫衣", return_meta=True)
                for _ in range(8)
            ]
        )

    results = asyncio.run(save_concurrently())
    result_file = tmp_path / "jsonl" / "mardi卫衣_full_data.jsonl"
    rows = result_file.read_text(encoding="utf-8").splitlines()

    assert sum(bool(result["created"]) for result in results) == 1
    assert sum(bool(result["duplicate"]) for result in results) == 7
    assert len(rows) == 1


def test_postgres_dedup_failure_never_falls_back_to_jsonl(tmp_path, monkeypatch):
    from src import config
    from src import storage
    from src.web import auth

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GOOFISH_OWNER_ID", "11111111-1111-4111-8111-111111111111")
    monkeypatch.setenv("GOOFISH_TASK_NAME", "mardi卫衣")
    monkeypatch.setattr(auth, "is_multi_user_mode", lambda: True)
    monkeypatch.setattr(config, "STORAGE_BACKEND", lambda: "postgres")
    monkeypatch.setattr(config, "DB_DEDUP_ENABLED", lambda: True)
    monkeypatch.setattr(config, "JSONL_FALLBACK_ON_DB_ERROR", lambda: True)
    monkeypatch.setattr(storage, "get_storage", lambda: (_ for _ in ()).throw(RuntimeError("storage unavailable")))

    result = asyncio.run(utils.save_to_jsonl(_record("123456789"), "mardi卫衣", return_meta=True))

    assert result["saved"] is False
    assert result["backend"] == "storage"
    assert not (tmp_path / "jsonl").exists()
