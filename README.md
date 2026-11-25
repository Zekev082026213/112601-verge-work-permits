# 道路绿带分段养护的进场许可与交班

路段编号来自两县道路台账，辅助点标明可同时使用的队伍数量。占用和通行时段均按同一作业日的分钟记录。现场回报可注明实际查验时刻。

本仓库现在包含两部分：

- `evidence_desk.py`：合成台账、分批事实和合作方独立回执（原有资料台）。
- `permit_desk.py` / `permit_core.py`：县区值班台、班组、现场管控点共用的作业许可服务；`static/index.html` 是无构建的中文操作页。
- `permit_service.py`：同一服务的兼容命名入口。

## 联调入口

使用 Python 3.11.2 标准库。

```sh
python3 -m unittest -v

# 终端 1：资料台，默认 8765
python3 evidence_desk.py --port 8765

# 终端 2：作业许可服务，默认 http://127.0.0.1:8766
python3 permit_desk.py --port 8766 \
  --evidence-url http://127.0.0.1:8765
```

浏览器打开 <http://127.0.0.1:8766/>。许可服务启动时会读入 `data/register.json` 和已到达的 `data/messages.json`；点击页面上的“拉取 /messages”和“核对 checkpoint-4/5”可走完整 HTTP 证据联调。

也可以只启动许可服务：

```sh
python3 permit_desk.py
```

## 资料台接口

`GET /register` 读取 `data/register.json`。 `GET /messages?after=0&size=30` 从 `data/messages.json` 返回一页到达记录。消息含 `sequence`、`received_at`、`source` 和 `facts`。用返回的 `cursor` 读取下一页，游标顺序是接收顺序。

`GET /partner?action=操作&desk=合作方` 查询 `data/partner-queries.json` 中对应的 `fact`。配置 `unavailable_first` 的查询第一次返回 503，此次查询未能取得回执，同一查询后续可取得已记录的事实。未知查询返回 404。可以用 `--data` 指向另一组同名文件。

## 作业许可服务 API

所有 JSON 接口也支持 `/api` 前缀，例如 `/api/board` 与 `/board` 等价。

### 共同看板与等待条件

- `GET /board?at=141`：许可、申请、可继续作业、被阻等待条件、通行影响、待核动作和可交还班组。
- `GET /waiting?permit=p-8&at=141`：某申请/许可的具体等待条件。
- `GET /waiting?crew=crew-e&at=141`：某班组全部等待项。
- `GET /impacts?village=V8&at=126`：村庄提前通行后的“可改排 / 须等腾路 / 通路已核实”分类。
- `GET /duty/handover`：预览本班交班报告。
- `POST /shifts/handover`：归档交班报告、开始下一班并换发所有未完成许可的准入凭证。

等待条件使用稳定 code，常见值：

- `county_approval_required`：还缺管辖县正式核定，临时意向不算许可。
- `shared_site_conflict`：共用辅助点容量不足，返回当前持有许可和剩余依赖路段。
- `segment_conflict`：同一路段时段冲突。
- `village_passage_conflict`：与村里通行窗口冲突。
- `field_readiness_required`：本班现场管控点尚未确认进场条件。
- `stale_credential`：旧班凭证/旧回执试图激活换班后的新凭证。

### 班组与县核定

```sh
# 班组申请：路段、时段、实际辅助点
curl -s -X POST http://127.0.0.1:8766/proposals \
  -H 'Content-Type: application/json' \
  -d '{"id":"p-10","crew":"crew-n","segments":["R13"],"sites":["bay-5"],"window":[210,240]}'

# 查看哪些无冲突部分可先核定
curl -s http://127.0.0.1:8766/proposals/p-8/parts

# 县只核定自己管辖的无冲突部分；可传调整后的 window
curl -s -X POST http://127.0.0.1:8766/proposals/p-8/approvals \
  -H 'Content-Type: application/json' \
  -d '{"county":"east","window":[160,205],"by":"east-duty"}'

# 未开工段申请改排；带 county 时直接走县核定
curl -s -X POST http://127.0.0.1:8766/proposals/p-8/reschedule \
  -H 'Content-Type: application/json' \
  -d '{"window":[160,205],"county":"east","at":142}'
```

跨县辅助点不要求重复代替另一县审批，但 `evaluate`/`waiting` 会把该辅助点关联到的两县路段、既有许可和通行承诺都作为硬约束返回。

### 现场确认、进场和逐段交还

```sh
# 现场管控点确认本班进场条件
curl -s -X POST http://127.0.0.1:8766/permits/p-9/readiness \
  -H 'Content-Type: application/json' \
  -d '{"ready":true,"at":130,"by":"checkpoint-5"}'

# 凭证为当前班凭证；旧 token 在交班后会得到 409 stale_credential
curl -s -X POST http://127.0.0.1:8766/permits/p-9/enter \
  -H 'Content-Type: application/json' \
  -d '{"segment":"R13","at":132}'

# 逐段交还
curl -s -X POST http://127.0.0.1:8766/permits/p-7/return \
  -H 'Content-Type: application/json' \
  -d '{"segments":["R11"],"at":137,"crew":"crew-w"}'

# 共用辅助点实地核对清空后，才会释放对应许可的占用 claim
curl -s -X POST http://127.0.0.1:8766/field/site-checks \
  -H 'Content-Type: application/json' \
  -d '{"site":"bay-4","permit":"p-7","state":"clear","at":170,"by":"checkpoint-4"}'
```

### 断联终端与独立回执

```sh
# event_id 相同的补传幂等，不会重复改变状态
curl -s -X POST http://127.0.0.1:8766/field/reports \
  -H 'Content-Type: application/json' \
  -d '{"event_id":"terminal-retry-1","kind":"clearance","permit":"p-7","segment":"R11","at":136}'

# 从 evidence_desk 拉消息
curl -s -X POST http://127.0.0.1:8766/sync/messages \
  -H 'Content-Type: application/json' \
  -d '{"evidence_url":"http://127.0.0.1:8765"}'

# 第一次 checkpoint-4 可能 503；再次调用即可取得事实
curl -s -X POST http://127.0.0.1:8766/sync/partner \
  -H 'Content-Type: application/json' \
  -d '{"evidence_url":"http://127.0.0.1:8765"}'
```

找不到许可的现场记录不会被丢弃：会进入 `inbox`、写入 `discrepancies`，并保留为实际状态观察。合作方回执只用于核对“实际发生了什么”，不会把交班后失效的准入凭证重新激活。

## 内置场景的关键结论

- 村 `V8` 通行从 `[175,195]` 提前到 `[138,158]` 后：
  - `p-7/R11` 已有进场事实，分类为 `active_must_clear_path`，须先腾路；合作方 `checkpoint-4` 确认 `seen_at=136` 已清场后，变为 `clear_path_verified`。
  - `p-7/R12` 和尚未发证的 `p-8/R12` 均为 `can_reschedule_before_start`。
- 交还 `R11` 不会释放 `bay-4`：`R12` 仍是依赖工序。所有相关路段交还后，还必须提交辅助点实地清空核对。
- `p-8` 在 `141` 会查到正式县核定、`bay-4` 被 `p-7` 剩余依赖占用、`R12` 冲突和 `V8` 通行窗口等具体条件。
- `p-9/R13/bay-5` 不依赖 `bay-4`；完成 `east` 核定和现场确认后可继续，不受 `p-8` 阻塞影响。
- 交班报告包含 `shift.commitments`、`open_commitments`、`pending_field_actions` 和 `returnable_by`；交班后状态不丢失，可继续受理新申请。
