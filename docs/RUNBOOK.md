# WAVE DESK运行手册

更换班次或复算派单时使用。先确认 `/health` 返回 `ok`，再检查以下入口和凭证中的 `run_id`。

| 文档或路由 | 用途 |
|---|---|
| `sample_data/pick_manifests_sample.json` | 同时提供拟合、校准、回放和当班的样例 |
| `GET /api/waveclerk/overview` | 默认额度和样例处置 |
| `POST /api/waveclerk/run` | 用 `capacity` 和 `strategy` 调整派单，用 `review_slots` 调整下巷复核名额，也可同时提供 `records` 与 `as_of` |
| `GET /api/waveclerk/stages/<环节>` | 样例的分环节核对，可传相同额度、策略、复核名额 |

导入 JSON 对象时 `records` 为 1–2500 条单据，`as_of` 为整数工日；默认第 96 日。额度接受 1–60，策略接受 `balanced` 或 `focus`，`review_slots`（下巷复核名额）接受 1–60，默认 6。入站异常保留于第一环节。整批缺少成熟窗口时响应 422 并给出原因。

```sh
docker compose exec -T app python -m waveclerk.entry evaluate --input sample_data/pick_manifests_sample.json --capacity 9 --review-slots 4
```

在网页筛选单号、作业区或原因，点击结果中的单号查看完整字段与处置证据；放行结论（直接放行/先复核/压后待核）见"放行单签发"环节与单据详情。下载 JSON 可检视结果、对照原始资料摘要和模型特征版本。
