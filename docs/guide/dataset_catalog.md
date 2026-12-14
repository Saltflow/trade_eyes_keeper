# 查询资料与归档

`data/dataset_catalog/catalog.sqlite3` 记录当前主机的文件、来源、哈希、解析状态和所属数据集。行情、披露时点、公告、原文、提取结果与历史研究归档可分别查询。索引有自己的更新时间。

## 飞书查询

- 先用 `list_datasets` 和 `get_dataset_details` 核对批次、日期和缺口。
- 按标的用 `list_dataset_files`、`query_dataset_documents` 查文件和原件。分页结果需结合 `total`。
- 已有文字可用 `read_dataset_text` 分页读取。`data_find`、`data_read`、`data_search` 和 `search_report_text` 用于已授权的资料和报告。

`available` 可能仅表示已登记文字或 JSON。PDF、文字及两者配对按文档去重，缺口可能重叠。没有原件时不能把缓存当成原始披露。遇到估值或研究请求，转到 [XBorder](../design/pi_xborder_agent.md)。

## 维护目录

运行 `python scripts/build_dataset_catalog.py` 重建索引，再用 `python scripts/export_dataset_catalog.py` 导出最近已提交的快照。构建未完成时，核对快照 `build_id` 和更新时间。导出不上传业务文件。

`python scripts/backfill_dataset_documents.py` 预览已登记原件的补取队列。执行补取会访问外部来源，需遵守来源限制并设置数量及时间预算。补取后重建目录。
