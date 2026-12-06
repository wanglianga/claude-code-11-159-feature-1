# 印酷云 PrintFlow · 定制印刷业务应用

> 客户说“就按这个印”，必须对应**一份确定的文件、纸张和数量**。
> 本项目实现了一条带严格状态机的定制印刷业务链：
> **客户下单 → 客服整数分报价（含有效期）→ 客户接受后规格冻结 → 印前上传校样（新身份+内容摘要+字节校验）→ 内审与客户对同一当前版本双审 → 两方齐签生成一次性生产许可 → 车间争领一次并记录操作者/开工时刻 → 完工**，
> 以及规格变更（停工/重审）、开工后取消受理、并发竞争、下载权限、重启续办等完整受理结果。

技术栈：**React 18 + TypeScript + Vite**（四个完整业务页面 + 登录/身份切换）｜ **FastAPI + SQLite（显式事务）**｜ 本地受控附件目录（真实文件字节 + SHA-256）｜ Docker / Compose 一键启动。

> 按题目要求，不实现拼版与专业 PDF 渲染；校样样例为可在浏览器直接预览的 PNG，并附简单附件清单与真实下载权限。

---

## 1. 目录结构

```
/workspace/159
├── Dockerfile & docker-compose.yml      # 一键容器化（多阶段构建前端 + FastAPI 单端口托管）
├── README.md
├── backend/
│   ├── requirements.txt
│   ├── pytest.ini
│   ├── app/
│   │   ├── main.py                      # FastAPI 入口、异常处理、CORS、SPA 托管、启动播种
│   │   ├── config.py / db.py            # 配置、SQLite schema、连接与显式事务
│   │   ├── security.py                  # PBKDF2 密码哈希 + HMAC 无状态令牌（密钥持久化）
│   │   ├── storage.py / pngutil.py     # 受控附件存储/哈希校验 / 纯标准库 PNG 样例生成
│   │   ├── schemas.py / deps.py         # 请求模型 / 认证与角色依赖
│   │   ├── errors.py / audit.py         # 业务错误 / 审计事件与角色待办派生
│   │   ├── serializers.py               # 行→JSON、完整性报告、规格哈希
│   │   ├── workflow.py                  # 全部业务状态机与事务（核心）
│   │   ├── seed.py                      # 6 个演示账号 + 14 个覆盖全状态的订单与真实 PNG
│   │   └── routers/                     # auth / orders / proofs / workshop / files
│   ├── tests/                           # 32 个 pytest 用例（含并发线程竞争）
│   └── scripts/demo_scenario.py         # 真实 HTTP 端到端时序/竞争/权限场景，产出时间线 JSON
└── frontend/
    ├── package.json / vite.config.ts / tsconfig.json
    └── src/
        ├── App.tsx / main.tsx / store.tsx / api.ts / types.ts / index.css
        ├── components/（ui.tsx 通用控件、business.tsx 规格表单/报价行/校样详情/时间线/灯箱）
        └── pages/（Login、CustomerPage、ServicePage、PrepressPage、WorkshopPage）
```

运行期数据默认在仓库 `data/`（SQLite `printshop.db`、`attachments/`、`scenario-timeline.json`、`.secret_key`）；
容器内由 `PRINT_DATA_DIR=/data` 指向命名卷。

---

## 2. 一键启动（Docker / Compose，推荐）

环境需安装 Docker 与 Docker Compose 插件。在仓库根目录：

```bash
docker compose up --build
# 首次构建约 3–8 分钟（Node 构建前端 + pip 安装后端依赖）
```

启动后：

- 业务平台（前端 + API 同端口）：<http://localhost:8000>
- Swagger / OpenAPI 3.x 文档：<http://localhost:8000/docs>（`/openapi.json`）
- 健康检查：<http://localhost:8000/api/health>

数据持久化在 Docker 卷 `printshop-data`；首次启动自动建表并写入演示账号与样例。
停止：`docker compose down`；连同数据清除：`docker compose down -v`。

> 本交付所在的验证容器内**没有 Docker CLI / 守护进程**，因此 Docker 镜像未在该环境实际构建；
> 已用下方“本地开发”方式对同一套代码完成全部运行与验证（见第 6 节真实结果）。Dockerfile 与 Compose 按标准多阶段/卷/健康检查编写，可直接在带 Docker 的环境执行。

---

## 3. 本地开发启动（已在本环境实际执行）

预装运行时（题目环境固定入口）：Python `/opt/python-3.12/bin/python3`（3.12.10）、Node `/opt/node-22/bin/node`（22.14.0）。

### 3.1 后端

```bash
cd /workspace/159/backend
/opt/python-3.12/bin/python3 -m venv .venv
.venv/bin/pip install -r requirements.txt \
  -i https://pypi.tuna.tsinghua.edu.cn/simple
.venv/bin/python -m app.seed                 # 可选：手动建库+播种（服务启动时也会自动播种，幂等）
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
```

> 若以 `node` 用户运行且 `/home/node/.npm` 等目录不可写，pip 不受影响；前端 npm 可加
> `--cache /tmp/npm-cache`。pip 已配置清华源，npm 已配置 npmmirror。

### 3.2 前端（两种方式）

方式 A —— 开发服务器（热更新，`/api` 代理到 8000）：

```bash
cd /workspace/159/frontend
/opt/node-22/bin/npm install
/opt/node-22/bin/npm run dev                 # http://127.0.0.1:5173
```

方式 B —— 构建后由 FastAPI 单端口托管（与 Docker 一致）：

```bash
cd /workspace/159/frontend
/opt/node-22/bin/npm run build               # 产出 frontend/dist
# 再启动后端，访问 http://127.0.0.1:8000 即为完整应用
```

---

## 4. 测试账号（密码均为 `demo1234`）

登录页提供六张“一键切换身份”卡片；顶栏头像菜单也可随时切换演示身份（页面按用户 id 重新加载其权限与待办）。

| 用户名 | 姓名 | 角色 | 说明 / 演示重点 |
| --- | --- | --- | --- |
| `customer` | 王晓明 | 客户 | 14 个种子单的主要客户：待接受报价（含 1 个已过期报价）、待批校样、换稿失效历史、变更/取消 |
| `customer2` | 李婉 | 客户 | 第二客户，用于验证**跨客户下载 403** 与自有订单 |
| `service` | 林客服 | 客服 | 待报价队列、变更报价/驳回、取消受理（通过即停工旧工单） |
| `prepress` | 陈印前 | 印前 | 上传校样、字节完整性、内审通过/退改、送客户（串行/并行两种节奏） |
| `workshop` | 赵机长 | 车间（WS-01） | 可领许可、领取开工、完工；种子中持有进行中工单 |
| `workshop2` | 孙岗 | 车间（WS-02） | 与 `workshop` 并发争领同一许可的“第二浏览器” |

种子数据覆盖：待报价、已报价待接受、过期报价、规格冻结、审批中（客户已查看未批准）、
同名换稿导致旧批准失效（ORD-000006）、双审通过待领取（ORD-000001 等）、已开工工单、
开工后变更已接受导致旧工单停工（ORD-000013）、开工后变更待报价（ORD-000007）、
取消已受理（ORD-000008）、取消待受理（ORD-000010）、刚上传待内审（ORD-000011）、
内审已过待送客户（ORD-000012）、客户二自有订单（ORD-000014）。

---

## 5. 业务规则与关键实现（对照题目）

1. **确定的文件/纸张/数量**：订单规格字段（纸张、尺寸名、毫米尺寸、单双面、整数份数、交付日）随需求提交；
   客服报价行 `quote_lines` 全部以**整数分** `amount_fen` 存储，报价带 `valid_from/valid_until` 与状态。
   客户接受报价即在事务内写入 `frozen_spec_json` 快照与规范化 SHA-256，订单进入 `frozen`。
2. **改规格走变更申请**：冻结后初始报价关闭（`ORDER_NOT_QUOTABLE`）；客户提交 `change_requests`（含新规格）
   → 客服出具变更报价 → 客户接受时 `spec_version+1`、更新冻结快照；同一事务内把旧规格校样的未完成请求
   置 `withdrawn`、旧批准 `valid=0`、未领取许可 `revoked`、已领取工单 `stopped` 并写停工原因。
   系统保证“旧价已接受”与“工单用新数量”不可能并存——许可绑定 `spec_version + spec_hash`，领取时双重核对。
3. **校样身份与字节**：每次上传都生成新 `proof_uuid`、订单内递增 `version_no` 与主文件 SHA-256；
   **文件名相同、字节不同仍是新版本**。文件写入受控目录（服务端内容寻址键，用户文件名只用于展示/下载头，杜绝路径穿越）。
   审批与合并/领取前对主文件、预览、全部附件做真实字节+摘要校验；**附件缺失或字节被改返回 409 `FILE_INTEGRITY_FAILED` 并阻止审批**。
   上传支持 `Idempotency-Key`，重复提交/网络重试返回同一校样身份；并发同键由 `BEGIN IMMEDIATE` 串行化裁决。
4. **一种送审组织，两条办理轨道**：每个校样版本固定有 `internal` 与 `customer` 两条 `review_tasks`。
   内审任务在上传时建立（真实请求时刻）；客户任务在印前点击“送客户”时激活（`requested_at`）。
   因此**串行**（先内审通过→再送客户→客户批）与**并行**（上传即送→两方各自办理）是同一模型的两种操作顺序，没有两套代码。
5. **合并放行条件**：仅当同一 `proof_version` `is_current=1`、属于当前 `spec_version`、字节完整，
   且两条任务均 `status=approved AND valid=1`（客户任务必须已送审）时，在审批事务内生成唯一 `permits`
   （`proof_version_id UNIQUE`，许可号 `PMT-{proof_id:06d}`）。客户打开图片只写 `viewed_at`（界面明确标注“查看≠批准”），
   任何“已查看”都不能替代显式批准。
6. **并行遇修改**：上传新版即取代同规格旧版——旧版 pending 任务撤回、已批准任务置失效；
   旧通知/旧版本页面展示历史样与“不可审批”遮罩，对旧任务的迟到办理返回 `409 REVIEW_NOT_PENDING`，客户必须对新版重审。
7. **车间一次性领取与并发**：`POST /api/workshop/permits/{id}/claim` 在 `BEGIN IMMEDIATE` 内复核
   订单未取消、许可 `issued`、规格哈希一致、同版双审有效、字节完整、无活动工单，
   再执行条件更新 `UPDATE permits ... WHERE id=? AND status='issued'`，以 `rowcount==1` 作为争领最终裁决；
   胜者创建 `work_orders`（`WO-{permit_id:06d}`），记录操作者 `operator_name`、工位、`claimed_at/started_at`（领取即确认开工）。
   败者收到 `409 ALREADY_CLAIMED` 及胜者姓名/时刻/工位。
8. **开工后不覆盖工单**：存在 `active` 工单时上传新校样直接 `409 ACTIVE_WORK_ORDER`；
   客户改稿/取消经申请→报价/受理后，旧工单保留为 `stopped` 记录（含原因与时刻），新规格走全新双审与新许可、新领取。
9. **权限分离与下载控制**：四类角色 + 客户数据归属。文件接口支持 `Authorization: Bearer` 与 `?access_token=`（供 `<img>`），
   客户只能下载本人订单文件，跨客户 403、匿名/伪造令牌 401；客服/印前/车间为生产协作角色可访问。
   所有越权角色调用返回 403。
10. **重启续办**：SQLite 文件 + WAL + 持久化 HMAC 密钥（`data/.secret_key`）；报价、待审、退改、许可、工单、
    幂等键、审计事件均落库。重启后待办由数据库状态实时派生，已领取工单可继续完工/被停工。
11. **真实请求与待办**：`audit_events` 记录每个动作（含操作者、角色、JSON 明细、UTC 毫秒时间），
    订单详情与各页面“流转记录”展示；`/api/auth/todos` 按角色从真实任务/申请状态派生待办（报价接受、客户审批、
    内审、待送客户、退改、变更报价、取消受理、可领许可、进行中/停工工单），不依赖按钮默认值制造取舍。

---

## 6. 验证方式与**实际执行结果**（本环境真实运行）

### 6.1 后端自动化测试（32 个用例，全部通过）

```bash
cd /workspace/159/backend
.venv/bin/python -m pytest tests/ -q
# 结果：32 passed
```

覆盖：登录/角色隔离、参数校验、整数分报价与合计、接受冻结、过期/被取代报价、变更全流程与重复申请、
取消受理、客户隔离；串行/并行合并、退改必填意见与 rework 待办、同名换稿新身份+旧批准失效+旧许可撤销、
pending 请求撤回与迟到批准拒绝、**字节篡改/附件缺失阻止审批**、幂等上传、冻结前上传拦截；
**两线程争领同一许可仅一个成功**、并发批准与换稿一致性、开工后上传拦截、变更接受后旧工单停工+新规格重审领取、
开工后取消停机、完工；**跨客户下载 403 / 匿名 401 / query token 预览 / PNG 魔数与摘要头一致**；
新连接与新 TestClient 持久化、六角色待办派生。

### 6.2 真实 HTTP 端到端场景脚本（22/22 断言通过）

先启动后端（第 3.1 节），然后：

```bash
cd /workspace/159/backend
.venv/bin/python scripts/demo_scenario.py http://127.0.0.1:8000
# 产物：data/scenario-timeline.json（30 条真实时间线事件 + 22 条断言）
```

脚本对运行中的服务发真实请求，并用 **1 秒真实睡眠代表 1 个业务分钟（60 倍压缩）**，时间戳全部取自服务端记录：

- **S1 串行无改样单**：上传后内审 2 分钟批准（此时客户未送审、不放行）→ 送客户 → 客户 5 分钟批准 → 齐签；
  实测上传→放行 **7.41s 墙钟（映射 ≈7 逻辑分钟）**，客户请求→批准 5.12s。
- **S2 并行无改样单**：上传即同版送客户；内审第 2 分钟批准（不放行）；客户第 5 分钟批准 → 合并；
  实测上传→放行 **5.36s（映射 ≈5 逻辑分钟）**，与串行形成对照。
- **S3A 并行第 2 分钟内审发现错字**：客户在第 ~1.5 分钟已明确批准 v1（真实记录），内审退改后同名上传 v2
  → 核验旧客户批准 `status=approved, valid=false`（失去当前效力）、旧任务再批准 `409 REVIEW_NOT_PENDING`、v2 双审后许可绑定新稿。
- **S3B**：客户仅查看（`viewed_at` 记录、未批准）即换稿 → 旧客户任务 `withdrawn`，迟到批准被拒，v2 正常放行。
- **R1 双浏览器争领**：`workshop`(WS-01) 与 `workshop2`(WS-02) 用屏障并发领取同一许可 →
  实测 **workshop2（孙岗）200 领取成功（WO-000012，含操作者与开工时刻），workshop 收到 409 ALREADY_CLAIMED 并带回胜者信息**。
- **P1 下载权限**：本人 200 且字节为真实 PNG（`\x89PNG` 魔数）、`X-Content-SHA256` 与库内一致；
  跨客户 403、匿名 401、`?access_token=` 预览 200。

### 6.3 前端构建与联调

```bash
cd /workspace/159/frontend
/opt/node-22/bin/npm run build     # tsc --noEmit 严格类型检查 + vite build 成功
# 产物 dist/index.html + assets/index-*.js (≈215 KB) + css (≈16 KB)
```

构建后由 FastAPI 托管验证（实际 curl）：`GET /` 返回前端入口、`/assets/index-*.js` 200（223 KB）、
`/api/health` 200、`/api/service/queues` 200（4 待报价 / 1 变更 / 1 取消）、`/docs` 与 `/openapi.json` 200。

此外用 jsdom 加载**生产构建产物**并桥接真实后端做了运行时交互冒烟（10/10 通过、零控制台错误）：
六个演示账号卡片均能登录并渲染对应工作台（客户/客服/印前/车间/车间二）；
客户在 UI 上打开 ORD-000003 并点击“明确批准校样”→ 弹窗确认 → 后端合并放行并弹出“两方齐签”；
印前在 ORD-000011 上完成“内审通过”并点击“送客户审阅”成功；客服切换变更队列正常；
车间在看板点击“领取并开工”领取 ORD-000001 成功（记录操作者/工位/开工时刻）。
（验证容器无系统 Chromium 依赖且非 root，故未做像素级浏览器截图；React 严格类型检查 + 生产构建 + 上述 DOM 交互冒烟共同覆盖前端运行时。）

### 6.4 重启续办实测

停止并重新启动 uvicorn 后：`workshop2` 仍能查到争领胜出的 `WO-000012 active（孙岗 WS-02）`，
种子工单 WO-000002/000003 active、WO-000004 stopped 均在；客户待办（报价、客户审批、取消受理）完整可继续办理。

> 说明：本环境无 Docker CLI，故未执行镜像构建；无系统浏览器，UI 运行时以 `tsc` 严格检查、生产构建、
> FastAPI 静态托管 HTTP 冒烟与接口级/场景级自动化验证覆盖。若在有 Docker 的机器执行 `docker compose up --build`，
> 即得到可访问的完整应用。

---

## 7. 主要 API（OpenAPI 见 `/docs`）

- 认证：`POST /api/auth/login`、`GET /api/auth/me`、`GET /api/auth/todos`
- 订单：`POST/GET /api/orders`、`GET /api/orders/{id}`、`GET /api/orders/{id}/timeline`
- 报价：`POST /api/orders/{id}/quotes`（客服）、`POST /api/quotes/{id}/accept`（客户，初始/变更通用）
- 变更：`POST /api/orders/{id}/change-requests`、`POST /api/change-requests/{id}/quote|reject|withdraw`
- 取消：`POST /api/orders/{id}/cancel-requests`、`POST /api/cancel-requests/{id}/handle`
- 客服队列：`GET /api/service/queues`
- 校样：`POST /api/proofs/upload`（multipart，`Idempotency-Key` 可选）、`GET /api/proofs/{id}`、
  `POST /api/proofs/{id}/send-customer|view`、`POST /api/reviews/{taskId}/decide`
- 车间：`GET /api/workshop/permits`、`POST /api/workshop/permits/{id}/claim`、
  `GET /api/workshop/work-orders`、`POST /api/workshop/work-orders/{id}/complete`
- 文件：`GET /api/files/{id}/content?inline=1|download=1&access_token=`

错误统一为 `{"error": {"code": "...", "message": "...", ...}}`，关键 code：
`BAD_CREDENTIALS / UNAUTHORIZED / FORBIDDEN / ROLE_FORBIDDEN / VALIDATION_ERROR /
QUOTE_EXPIRED / QUOTE_SUPERSEDED / ORDER_NOT_QUOTABLE / SPEC_NOT_FROZEN / CHANGE_ALREADY_OPEN /
CANCEL_ALREADY_OPEN / FILE_INTEGRITY_FAILED / NOT_SENT_TO_CUSTOMER / REVIEW_NOT_PENDING /
ACTIVE_WORK_ORDER / ALREADY_CLAIMED / SPEC_MISMATCH / ORDER_CANCELLED / IDEMPOTENCY_CONFLICT`。

---

## 8. 演示建议路径（约 5 分钟走完全链路）

1. 登录页点 **王晓明（客户）**：看待办与 ORD-000004 的 ¥920.00 报价行 → 接受 → 规格冻结；
   打开 ORD-000003（已查看未批准）对校样点“明确批准”或“退改”。
2. 顶栏切换 **陈印前（印前）**：在 ORD-000011 上传一张 PNG（可改字/换色后用同名再传一次）→
   内审通过 → 点“送客户”（串行）；或在新单上传后直接“送客户”（并行）。
3. 切换 **王晓明**：对新校样批准 → 出现生产许可。
4. 切换 **赵机长（车间 WS-01）**：在看板领取许可并开工；可再开一个无痕窗口登录 **孙岗（WS-02）** 争领同一许可，看到 409 结果。
5. 切换 **林客服**：处理 ORD-000010 取消受理（ORD-000010 尚在待报价）或 ORD-000007 的变更报价；
   接受变更后到车间页查看 ORD-000013/ORD-000007 的停工工单与重新放行流程。
6. 运行 `scripts/demo_scenario.py` 可一键复现 7/5 分钟时序与全部竞争/权限断言，查看 `data/scenario-timeline.json`。
