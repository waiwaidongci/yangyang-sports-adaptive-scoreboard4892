# 反馈驱动的下一场候选准入（Next-session candidate admission）

`prepare-next-session-admission` 在每场赛事结束后、下一场开播前，按**赛段**和**截止时刻**
把上一场的反馈与当前显示端证据合并，签发一份不可变的下一场候选准入。每个赛段返回
**可播显示端及其依据**；准入编号可重试回读，截止后的记录不进入本次签发。

```sh
python3 -m unittest tests.test_admission -v
python3 -m service --db state/admission.sqlite3 demo --scenario fixtures/admission-demo.json
make admission-demo
```

## 动作

| 动作（规范名） | 作用 |
| --- | --- |
| `prepare-next-session-admission` | 计算并签发准入；同编号同输入重试返回原文档（`reused: true`） |
| `read-admission-receipt` | 按准入编号回读已签发的原依据（`read_back: true`） |
| `admission-history` | 列出已签发准入（可按 `scope` 过滤） |
| `preview-next-session-admission` | 同样计算但不落库、不签发（`preview: true`） |

为兼容不同调用词汇，同一处理器还注册了别名：`issue-next-session-admission`、
`issue-candidate-admission`、`prepare-candidate-admission`、
`admit-next-session-candidates`、`admit-next-session`、`admit-candidates`、
`admit-candidate`、`grant-next-session-admission`、`grant-admission`、
`create-admission`、`new-admission`、`submit-admission`、`next-admission`、
`next-session-admission`、`prepare-admission`、`issue-admission`、
`candidate-admission`、`admission`；回读别名 `read-next-admission`、`read-admission`、
`read-next-session-admission`、`read-admission-detail`、`get-admission`、
`admission-receipt`、`admission-detail`；列表别名 `list-admissions`、`admissions`、
`admission-list`、`list-next-admissions`；预览别名 `admission-preview`、
`preview-admission`、`preview-next-admission`。

## 请求

```json
{
  "admission_id": "adm-demo-1",
  "scope": "river-track",
  "session": "next-meet",
  "deadline": 180,
  "epoch": 1,
  "segments": [
    {"segment": "opening", "cue": "open-cue", "channel": "track",
     "reading_distance": 28, "entries": 5, "requires_audio": true,
     "min_nits": 1500, "max_lag_ms": 250},
    {"segment": "awards", "cue": "awards-cue", "channel": "ceremony",
     "reading_distance": 28, "entries": 5, "requires_audio": true,
     "min_nits": 1500, "max_lag_ms": 250}
  ],
  "policy": {"segment_delay_tolerance": 1}
}
```

字段约定（与既有动作一致的校验区间）：

- 编号字段接受 `admission_id` / `admission` / `admission_no` / `admission_number` / `id`，
  使用与 receipt 相同的小写标识规则；`deadline` 接受 `deadline` / `cutoff` / `until` /
  `as_of` / `at`。
- `segments` 为 1–30 个赛段计划；元素可以是赛段名字符串（此时 `cue` 回退为赛段名，
  共享上下文可放在顶层或 `context` / `defaults` 对象中），也可以是完整对象。
  赛段上下文复用 `choose-announcement-output` 的口径：`channel`、`reading_distance`
  （3–100）、`entries`（1–25）、`requires_audio`、`min_nits`（0–6000）、
  `max_lag_ms`（0–5000）、`cue`。
- `epoch` 可选，缺省取当前活跃发布代际；反馈按该代际聚合。若已为下一场发布新版，
  可用上一场的 `epoch` 显式指定反馈代际。
- `policy.segment_delay_tolerance`（默认 1）：同一赛段内不超过该次数的延迟视为局部事件。

## 依据与裁决规则

每个 `segments[i].playable` 是通过全部硬门槛的显示端，按既有打分口径排序，每项带
`basis`（等价别名 `evidence`）：

- `basis.technical`：逐闸门结果 `gates` 与失败码 `failed_gates`，包括
  `channel`、`height`（字高 ≥ 视距×2）、`audio_capability`、`capacity`
  （`caption_columns // max(6, reading_distance // 4) ≥ entries`）、
  `source_enabled`、`online`、`brightness`、`frame_age`（>1500 ms 即不可作就绪证据）、
  `cue`（新帧必须核验到本赛段 cue）、`audio_sync`（音频延时超过 `max_lag_ms`）、
  `manual_fallback` / `legacy_manual`。
- `basis.feedback`：截止时刻前到达的 `announcement_read` / `announcement_delayed`
  计数、pending 数，以及与 `read-feedback-summary` 同一套贝叶斯收缩的赛段/全场阅读率。

反馈裁决（`rulings[].disposition`）：

1. 赛段内出现延迟且次数 ≤ 容差、且延迟只集中在一个赛段 → 该端在该赛段
   `segment_exclusion`（只退出该赛段），其余赛段照常准入。
2. 同一赛段延迟超过容差（`repeated_segment_delays`），或延迟出现在 ≥2 个赛段
   （`cross_segment_delays`）→ 该端 `whole_event_ban`（全场停用）。
3. 无延迟记录 → `admitted`；技术上无任何可播赛段 → `technically_ineligible`。

旧固件（schema 1，只能报告连通与亮度，无法证明 cue 与声画同步）在具备人工值守与
静态亮度时，按 `DOMAIN.md` 的边界仅以 `legacy_manual` / `manual_fallback` 层级
准入，排序低于 `verified` 新帧；无人工兜底的旧设备直接拒绝（`legacy_without_manual`）。
因此“缺提示不能入选”针对的是声称新协议却未核验所需 cue 的新帧；旧固件走人工兜底
是制度内的例外，且会在依据中显式标注层级。

## 甲 / 乙裁决示例（`fixtures/admission-demo.json`）

上一场数据：

- **甲 `board-a`**：现代 schema-2 端，四赛段（opening/race/closing/awards）帧均核验
  到对应 cue、音画 80 ms、帧龄 120 ms、容量 17 ≥ 5；opening/race/closing 各一条
  `announcement_read`，**awards（颁奖）恰好一条 `announcement_delayed`**。
- **乙 `board-b`**：schema-1 旧固件，四赛段均有 `announcement_read`、全场无事故，
  但无法证明声画同步与 cue，只能以 `legacy_manual` 人工兜底层级可播。

截止 180 签发 `adm-demo-1`，系统裁决：

- **甲：只退出颁奖（`segment_exclusion`，`ban_scope: "segment"`）**——
  `excluded_segments: ["awards"]`，opening/race/closing 仍为 `admitted_segments`，
  三个稳定赛段的可播榜首仍是甲的 `verified_frame`。理由是故障证据是单赛段单次延迟，
  赛段计数与收缩率都不支持把同一设备在无事故赛段一并撤下。
- **乙：`admitted`，层级 `legacy_manual`**，在包括颁奖在内的四个赛段作为人工兜底可播；
  颁奖赛段在甲退出后由乙顶替。
- **另一种代价已随裁决返回**（`rulings[board-a].tradeoff` / `alternative`）：
  若改用**全场停用甲**（`whole_event_ban`），甲在全部 4 个技术就绪赛段的能力都会被
  撤下，合计损失 68 个容量列（每赛段容量 17），4 个赛段的剩余可播端都只剩旧固件
  乙的人工兜底（`fallback_reliance_segments` 为四赛段），0 个赛段完全无播；
  即把一次局部颁奖延迟放大为全场容量与冗余损失。选择“仅退出颁奖”的代价则记录在
  `tradeoff.chosen.cost_summary`：颁奖段失去甲的已验证链路、依赖乙等兜底，且单次
  延迟样本仍可能在颁奖重演，下一场准入需复核该赛段反馈。

若颁奖后又到达一条甲在 race 的延迟（`received=220`），它晚于截止 180：

- 对 `adm-demo-1` 的重试与 `read-admission-receipt` 回读仍返回原裁决，晚到记录
  不会改写已签发文档（`next_admission.result` 为不可变快照）；
- 用新编号 `adm-demo-2`、更晚截止 300 准备下一次准入时，该记录进入证据，
  甲因跨 race/awards 两个赛段延迟被升级为 `whole_event_ban`。

## 截止、签发与回读语义

- 准入计算只用 `received <= deadline` 的反馈（与 `read-feedback-summary` 的
  as-of 口径一致）和 `at <= deadline` 的帧/绑定；晚于截止的记录列入
  `cutoff_evidence.late_records_excluded`（别名 `excluded_after_deadline`、
  `ignored_records`），不参与本次裁决，**下一次**用更晚截止的新编号准入才生效。
- 表 `next_admission(admission_id PRIMARY KEY, scope, session, deadline, epoch,
  request_hash, result, issued_at)` 保存签发时的完整文档。同编号同归一化请求哈希
  的重试直接回存快照并返回 `reused: true`，不新增签发、不重新计算；同编号不同输入
  返回 `409 admission_collision`。
- `read-admission-receipt` 只按编号读取快照，不重新评估当前状态，因此签发后的晚到
  记录、新帧或绑定变化都不能改写原依据。
- 动作不在 HTTP `Idempotency-Key` 重放集合内（与 `choose-announcement-output`
  一样由业务编号保证幂等）；CLI/HTTP/直接领域调用共享同一 SQLite 与同一套事务。

## 测试

- `tests/test_admission.py`：A/B 裁决与代价、重试/回读不可变、截止排除与下次生效、
  编号冲突、预览不落库、历史、CLI 子进程、四类硬门槛、旧固件人工兜底边界、
  请求归一化别名，以及 `fixtures/admission-demo.json` 的 32 步端到端播放与 CLI demo。
- 既有 74 个测试与全量 `python3 -m unittest` / `pytest -q` 保持通过。
