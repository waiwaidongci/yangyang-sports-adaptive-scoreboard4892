# 轮椅竞速场地的看板读数和播放配置的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`choose-announcement-output` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-scoreboard-program` | `edition`、`accepted` |
| 2 | `activate-scoreboard-program` | `edition`、`epoch` |
| 3 | `bind-display-controller` | `generation` |
| 4 | `ingest-scoreboard-frame` | `recorded` |
| 5 | `bind-display-controller` | `generation` |
| 6 | `ingest-scoreboard-frame` | `recorded` |
| 7 | `choose-announcement-output` | `selected`、`epoch` |
| 8 | `record-announcement-result` | `recorded`、`item` |
| 9 | `read-feedback-summary` | 业务成功 |
| 10 | `ingest-scoreboard-frame` | `recorded` |
| 11 | `choose-announcement-output` | `selected` |
| 12 | `bind-display-controller` | HTTP 409 |
| 13 | `read-decision-receipt` | 业务成功 |
| 14 | `sample-outcomes` | 业务成功 |

## 下一场候选准入场景

反馈驱动的赛段准入（甲颁奖单次延迟、其余赛段稳定；乙全场无事故但为旧固件）使用独立场景：

```sh
python3 -m service --db state/admission.sqlite3 demo --scenario fixtures/admission-demo.json
```

32 步覆盖建版、绑定、帧、按赛段决策与反馈、甲仅退出颁奖的裁决、乙旧固件人工兜底、
准入签发/重试/原编号回读、同编号异输入 409、别名回读与不落库预览。裁决口径、截止与
不可变语义见 [ADMISSION.md](ADMISSION.md)，回归见 `tests/test_admission.py`。
