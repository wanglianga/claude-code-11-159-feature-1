# 印酷云 PrintFlow · 定制印刷业务应用

> 客户说“就按这个印”，必须对应**一份确定的文件、纸张和数量**。
> 本项目实现了一条带严格状态机的定制印刷业务链：
> **客户下单 → 客服整数分报价（含有效期）→ 客户接受后规格冻结 → 印前上传校样（新身份+内容摘要+字节校验）→ 内审与客户对同一当前版本双审 → 两方齐签生成一次性生产许可 → 车间争领一次并记录操作者/开工时刻 → 完工**，
> 以及规格变更（停工/重审）、开工后取消受理、并发竞争、下载权限、重启续办等完整受理结果。

技术栈：**React 18 + TypeScript + Vite**（五个完整业务页面 + 登录/身份切换）｜ **FastAPI + SQLite（显式事务）**｜ 本地受控附件目录（真实文件字节 + SHA-256）｜ Docker / Compose 一键启动。

在此基础上新增**个性化信件订单**（题目第二轮要求）：基础已签核模板（PNG 底图 + 明确字段名的文字框）→ UTF-8 CSV 收件资料（**稳定行号、缺必填/未知字段/重复行号先列错误、电话/邮编保住前导零、同名同址仍是不同信件**）→ 客户核对**逐封实际字段 + 逐封预览**的收件清单后才放行 → 授权绑定文件摘要（**摘要只绑定文件，不代替客户可读内容**）→ 生产员另行核对 → 设备模拟（**有序封号、每作业准备 30 秒、每封 2 秒、卡纸/回执丢失后只能按真实已印封号补印**）→ 装封扫码与地址标签核对 → 客户导出本人处理清单。
派发两种模式（一封一作业 / 最多 20 封合派）都提供**每封取消申请与最终结果**：未派可撤，已派只能停整工单/核对；**100 封不故障时单封共 3200 秒（准备多、但每封可独立撤回）、20 封五批共 350 秒（准备少、但单封与整批都不可单独撤回）**，清楚显示吞吐与撤回边界的代价。

> 按题目要求，不实现拼版与专业 PDF 渲染；校样样例为可在浏览器直接预览的 PNG，并附简单附件清单与真实下载权限。
> 个性化信件预览由 Pillow 把字段值画进 PNG 底图的字段框内（随包 Noto Sans SC 字体），不依赖系统字体。

---

## 1. 目录结构

```
/workspace/159-feature-1
├── Dockerfile & docker-compose.yml      # 一键容器化（多阶段构建前端 + FastAPI 单端口托管）
├── README.md
├── backend/
│   ├── requirements.txt
│   ├── pytest.ini
│   ├── app/
│   │   ├── main.py                      # FastAPI 入口、异常处理、CORS、SPA 托管、启动播种
│   │   ├── config.py / db.py            # 配置、SQLite schema、连接与显式事务
│   │   ├── security.py                  # PBKDF2 密码哈希 + HMAC 无状态令牌（密钥持久化）
│   │   ├── storage.py / pngutil.py     # 受控附件存储/哈希校验 / 纯标准库 PNG 样例与模板底图生成
│   │   ├── schemas.py / deps.py         # 请求模型 / 认证与角色依赖
│   │   ├── errors.py / audit.py         # 业务错误 / 审计事件与角色待办派生
│   │   ├── serializers.py               # 行→JSON、完整性报告、规格哈希
│   │   ├── workflow.py                  # 印刷订单/校样/许可/工单状态机与事务（核心）
│   │   ├── letters.py                   # 个性化信件：模板签核/CSV 校验/清单授权/设备作业/装封（核心）
│   │   ├── letters_csv.py               # UTF-8 CSV 强校验、稳定行号、错误清单
│   │   ├── letters_render.py            # PNG 模板 + 字段名文字框逐封预览（Pillow + Noto Sans SC）
│   │   ├── seed.py                      # 7 个演示账号 + 14 个全状态订单 + 100 封个性化信件样例
│   │   └── routers/                     # auth / orders / proofs / workshop / files / letters
│   ├── assets/fonts/                    # 随包 Noto Sans SC（预览渲染中文，Docker 内一致）
│   ├── tests/                           # 48 个 pytest 用例（含并发线程竞争与个性化信件边界）
│   └── scripts/
│       ├── demo_scenario.py             # 印刷订单端到端时序/竞争/权限场景
│       └── letters_scenario.py          # 个性化信件 3200/350 秒、撤回边界、卡纸补印、权限场景
└── frontend/
    ├── package.json / vite.config.ts / tsconfig.json
    └── src/
        ├── App.tsx / main.tsx / store.tsx / api.ts / types.ts / index.css
        ├── components/（ui.tsx 通用控件、business.tsx 规格表单/报价行/校样详情/时间线/灯箱、letters.tsx 清单/设备面板）
        └── pages/（Login、CustomerPage、ServicePage、PrepressPage、WorkshopPage、LettersPage 个性化信件）
```

运行期数据默认在仓库 `data/`（SQLite `printshop.db`、`attachments/`、`scenario-timeline.json`、`letters-scenario.json`、`.secret_key`）；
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
cd /workspace/159-feature-1/backend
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
cd /workspace/159-feature-1/frontend
/opt/node-22/bin/npm install
/opt/node-22/bin/npm run dev                 # http://127.0.0.1:5173
```

方式 B —— 构建后由 FastAPI 单端口托管（与 Docker 一致）：

```bash
cd /workspace/159-feature-1/frontend
/opt/node-22/bin/npm run build               # 产出 frontend/dist
# 再启动后端，访问 http://127.0.0.1:8000 即为完整应用
```

---

## 4. 测试账号（密码均为 `demo1234`）

登录页提供七张“一键切换身份”卡片；顶栏头像菜单也可随时切换演示身份（页面按用户 id 重新加载其权限与待办）。
客户 / 印前 / 车间工作台顶部有「印刷订单 ↔ 个性化信件」两个工作区切换；装封账号直接进入个性化信件装封工作台。

| 用户名 | 姓名 | 角色 | 说明 / 演示重点 |
| --- | --- | --- | --- |
| `customer` | 王晓明 | 客户 | 14 个种子单的主要客户：待接受报价（含 1 个已过期报价）、待批校样、换稿失效历史、变更/取消 |
| `customer2` | 李婉 | 客户 | 第二客户，用于验证**跨客户下载 403** 与自有订单 |
| `service` | 林客服 | 客服 | 待报价队列、变更报价/驳回、取消受理（通过即停工旧工单） |
| `prepress` | 陈印前 | 印前 | 上传校样、字节完整性、内审通过/退改、送客户（串行/并行两种节奏） |
| `workshop` | 赵机长 | 车间（WS-01） | 可领许可、领取开工、完工；种子中持有进行中工单 |
| `workshop2` | 孙岗 | 车间（WS-02） | 与 `workshop` 并发争领同一许可的“第二浏览器” |
| `packing` | 周装封 | 装封 | 装封工作台：逐封扫码信件号与地址标签，错封退回复核，不互换客户资料 |

种子数据覆盖：待报价、已报价待接受、过期报价、规格冻结、审批中（客户已查看未批准）、
同名换稿导致旧批准失效（ORD-000006）、双审通过待领取（ORD-000001 等）、已开工工单、
开工后变更已接受导致旧工单停工（ORD-000013）、开工后变更待报价（ORD-000007）、
取消已受理（ORD-000008）、取消待受理（ORD-000010）、刚上传待内审（ORD-000011）、
内审已过待送客户（ORD-000012）、客户二自有订单（ORD-000014）。
个性化信件种子：基础已签核模板（含姓名/邮寄地址/备注/电话/邮编字段框）→ 100 封收件资料（第 2、11 行同名同址，仍是不同信件）→ 已核对放行、已通过生产核对、尚未派发；含装封账号。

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

### 个性化信件（本轮新增核心规则）

12. **一封 = 一条 CSV 记录（稳定行号）**：行号以文件记录序号为准并在信件上冻结；表头必须是客户签核过的映射。
    **编码固定 UTF-8**（可带 BOM，其他编码 422 `CSV_ENCODING`）；**缺必填值 / 未知字段 / 重复行号先逐条列出错误，且不生成任何信件**；
    电话、邮编按文本保留前导零；**姓名与地址完全相同也仍是不同信件**（不同 `LTR-*` 信件号、不同行号、不同预览摘要）。
    错误清单与审计中**不整段回显地址**（只保留首尾 2 字或用掩码）。
13. **模板签核 + 字段映射**：印前上传 PNG 底图与“明确字段名 + 文字框”的字段定义；客户**签核**（记录底图 SHA-256、字段定义摘要、CSV 列→模板字段映射、签署人与时间）。
    之后任何导入都必须与该映射一致，映射或模板变化需客户重新签核。
14. **逐封清单放行（摘要只绑定文件）**：客户看到的是**每位实际字段 + 逐封预览**的可读清单（每封唯一信件号与预览 SHA-256）；
    放行必须**逐封勾选全部信件号**并提交与当前清单一致的摘要，预览字节缺失/被改则禁止放行。授权记录绑定
    （CSV 摘要 + 模板签名 + 映射摘要 + 逐封信件摘要），**摘要只用于绑定文件，绝不替代客户可读内容**。
15. **换资料/映射必须重新确认**：只改一行地址会重渲染该封预览并使旧授权立即失效；重新导入 CSV（追加/替换）同样使旧授权失效并停掉未派作业。
    客户必须重新核对受影响清单、逐封确认后才能生成新授权；**不能只改 CSV 仍用旧授权**。
16. **生产员双重确认**：被指派生产员在派发前执行“生产核对”：校验授权文件绑定（CSV/模板/映射/逐封摘要）并核对清单内容；
    核对后派发才被允许（`PREPRESS_CHECK_REQUIRED`）。
17. **两种派发模式与撤回边界**：一封一作业（每封独立作业）或合派（**每批最多 20 封**），两者都提供每封取消申请与**最终处理结果**：
    - 未派（`ready`，或作业尚未被设备接受）→ 直接撤销，`outcome=withdrawn`；
    - 已派（整作业已被设备接受）→ 前台**绝不宣称取消成功**，返回 `pending` 待核；停整作业后按真实已印范围给出
      `stopped_not_printed` / `stopped_printed` / `printed_before_request`。
    **100 封不故障时一封一作业共 3200 秒（100×（30+2），准备多但每封可独立撤回）、合派五批共 350 秒（5×(30+20×2)，准备少却把更多未印信件锁进不可单独取消的作业）**，订单页给出实时计算与说明。
18. **设备模拟**：支持有序封号作业、每作业准备 30 秒（整作业接受即开启，作业内封号按 2 秒/封槽位）、按封号报告已印、卡纸与查询。
    设备一旦接受整作业就不保证单封撤销，只能停整作业并核对已印范围；**完成一作业再派下一作业**（`dispatch-next`）。
19. **卡纸/回执丢失恢复**：第 7 封卡纸时其前 6 封真实已印并逐封记录；查询返回最后已印封号与下一未印封号。
    **未取得明确已印/未印界不得整批重发**；存在任何已印封号时整批重发一律拒绝（防重复信件），只能补印未印封号，已印封号绝不重发。
20. **装封与导出权限**：装封人员领取装封清单、读地址标签，逐封扫码信件号与标签；不一致则该封信件**退回复核、不互换客户资料**。
    个人资料只对**订单客户、被指派生产员与必要配送员（装封）**可见；客服与其他客户 403；客户可导出自己的处理清单，**操作/生产人员不能导出其他订单通讯录**。

---

## 6. 验证方式与**实际执行结果**（本环境真实运行）

### 6.1 后端自动化测试（48 个用例，全部通过）

```bash
cd /workspace/159-feature-1/backend
.venv/bin/python -m pytest tests/ -q
# 结果：48 passed
```

原有 32 个用例覆盖：登录/角色隔离、参数校验、整数分报价与合计、接受冻结、过期/被取代报价、变更全流程与重复申请、
取消受理、客户隔离；串行/并行合并、退改必填意见与 rework 待办、同名换稿新身份+旧批准失效+旧许可撤销、
pending 请求撤回与迟到批准拒绝、**字节篡改/附件缺失阻止审批**、幂等上传、冻结前上传拦截；
**两线程争领同一许可仅一个成功**、并发批准与换稿一致性、开工后上传拦截、变更接受后旧工单停工+新规格重审领取、
开工后取消停机、完工；**跨客户下载 403 / 匿名 401 / query token 预览 / PNG 魔数与摘要头一致**；
新连接与新 TestClient 持久化、七角色待办派生。

新增 16 个个性化信件用例（`tests/test_personalized_letters.py`）：
种子 100 封与 **3200/350 秒**代价对照；**未知字段/缺必填**（错误不回显地址）**/重复行号/非 UTF-8** 先列错误且不生成信件；
**同名同址仍是不同信件号+不同行号+不同预览摘要**、电话/邮编前导零；逐封清单为客户可读内容且摘要只绑定；
**未逐封确认全部信件号拒绝放行**；**只改一行地址→旧清单摘要 MANIFEST_STALE→重新确认后才生成新授权**，且新授权需生产员重新核对；
跨客户/客服 403、装封可读；**客户可导出自己的处理清单而车间/装封/客服不能导出通讯录**；
未派第 10 封可直接撤销（withdrawn）；已接受批次取消第 10 封返回 **pending 待核**，停机后按真实已印给 `stopped_not_printed`、停机后不再继续印；
一封一作业准备 30 秒+2 秒/封+完成后才派下一作业；100 封 batch 3200/350；
**卡在第 7 封后回执丢失**：查询真实已印边界，错误/空边界/有已印时整批重发均 409，确认后只补 14 封未印、已印 6 封不重发；
装封扫码错位→退回复核且客户资料不变、未印不可装封；审计中地址被掩码、已印后取消最终结果标明“不是成功撤销”。

### 6.2 真实 HTTP 端到端场景脚本（22/22 + 42/42 断言通过）

先启动后端（第 3.1 节），然后：

```bash
cd /workspace/159-feature-1/backend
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

个性化信件场景（`scripts/letters_scenario.py`，产物 `data/letters-scenario.json`，**42/42 断言通过**）：

```bash
cd /workspace/159-feature-1/backend
.venv/bin/python scripts/letters_scenario.py http://127.0.0.1:8000
```

- **L1**：订单详情实时计算 100 封 **一封一作业 3200 秒、合派 5 批 350 秒**；
- **L2**：种子两条同名同址（LTR-000002 / LTR-000011）不同信件号/行号/预览摘要，电话 `0138…`、邮编 `05…` 前导零保留；
- **L3A**：从 0 派发全部计划，客户取消第 10 封 → **尚未派发，直接 `withdrawn`**，其余 99 作业仍在；
- **L3B**：合派 100 封分 5 批；设备接受首批（准备 30s，20 封槽位跨度 38s = 2s/封）；取消第 10 封 → **`pending` 不宣称取消成功**；
  停整批后真实已印 3 封，第 10 封最终 `stopped_not_printed`，停机后继续印 409；
- **L4**：卡在第 7 封 → 已印 6 封；查询返回最后已印/下一未印；无边界整批重发 409、错误已印范围 409、已印仍整批重发 409；
  确认边界后**只补 14 封未印、已印 6 封不重发**；
- **P2**：客户/印前/装封可读逐封预览，customer2 与客服 403；客户可导出自己的清单，车间/装封/客服导出 403；跨客户查看 403；
- **L5**：只修一行地址（不产生新信件号）→ 用旧清单摘要放行 409 `MANIFEST_STALE` → 重新逐封确认后生成新授权 → 未重新生产核对即派发 409 `PREPRESS_CHECK_REQUIRED`。

### 6.3 前端构建与联调

```bash
cd /workspace/159-feature-1/frontend
/opt/node-22/bin/npm run build     # tsc --noEmit 严格类型检查 + vite build 成功
# 产物 dist/index.html + assets/index-*.js（约 245 KB）+ css（约 18.5 KB）
```

构建后由 FastAPI 托管验证（实际 curl）：`GET /` 返回前端入口、`/assets/index-*.js` 200（约 245 KB）、
`/api/health` 200、`/docs` 与 `/openapi.json` 200（44 KB，包含 `/api/letters/*`）；登录后 `GET /api/letters/orders` 200；
客户下载逐封预览 `/api/files/{id}/content` 返回 200 `image/png`，`file` 识别为 “PNG image data, 800 x 1131”（已核对渲染出的字段名/字段值/信件号）。

此外用 jsdom 加载**生产构建产物**并桥接真实后端做了运行时交互冒烟（两轮共 17/17 通过、零控制台错误）：
- 印刷订单链：六个演示账号卡片均能登录并渲染对应工作台；客户在 ORD-000003 明确批准校样→合并放行；印前内审/送客户；车间领取 ORD-000001。
- 个性化信件链：登录页渲染 **7 张身份卡**；车间工作台切到「个性化信件」渲染 100 封订单与 **3200/350 秒代价条**；
  UI 上点击“派下一作业”→ 作业面板出现 → 点击“设备接受整作业” → 显示已接受/准备中并可“印 N 封/模拟卡纸/停机”；
  切换到客户 → 「核对逐封清单并放行」模态渲染逐封确认复选框（所选订单 10 封 → 10 个）并零控制台错误。
（验证容器无系统 Chromium 依赖且非 root，故未做像素级浏览器截图；React 严格类型检查 + 生产构建 + 上述 DOM 交互冒烟共同覆盖前端运行时。）

### 6.4 重启续办实测

停止并重新启动 uvicorn 后：`workshop2` 仍能查到争领胜出的 `WO-000012 active（孙岗 WS-02）`，
种子工单 WO-000002/000003 active、WO-000004 stopped 均在；客户待办（报价、客户审批、取消受理）完整可继续办理。

个性化信件同样实测重启续办：新建 20 封合派订单、设备接受作业并真实印出 5 封后停止进程，
以全新连接/进程重新启动：作业仍为 `accepted`、`printed_count=5`、`last_printed_no` 指向第 5 封；
`/query` 返回已印 5 封与下一未印封号，继续 `print` 从第 6 封开始（真实已印范围、装封/暂停状态全部来自数据库）。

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
- 个性化信件模板：`GET/POST /api/letters/templates`（PNG 底图 multipart + `fields_json`）、`POST /api/letters/templates/{id}/sign`（客户签核映射）
- 信件订单：`GET /api/letters/orders`、`GET /api/letters/orders/{id}`、`POST /api/letters/orders/{id}/import`（UTF-8 CSV）、
  `GET /api/letters/orders/{id}/manifest`（客户可读逐封清单）、`POST /api/letters/orders/{id}/release`（逐封确认放行）、
  `POST /api/letters/orders/{id}/prepress-check`（生产核对）、`POST /api/letters/orders/{id}/dispatch|dispatch-next`（派发）、
  `POST /api/letters/orders/{id}/revoke`（打印中撤权停新派发）、`GET /api/letters/orders/{id}/packing-list`、`POST /api/letters/orders/{id}/export`（客户导出）
- 单封信件：`GET /api/letters/{letterId}`、`POST /api/letters/{letterId}/update`（只修一行地址）、`POST /api/letters/{letterId}/authorize`（改后重新确认）、
  `POST /api/letters/{letterId}/cancel`（每封取消申请与最终结果）、`GET /api/letters/{letterId}/packing-entry`、
  `POST /api/letters/{letterId}/packing-scan|packing-review`（装封扫码/错封复核）
- 设备作业：`POST /api/letters/jobs/{jobId}/accept`（开启 30s 准备）、`POST /api/letters/jobs/{jobId}/print`（2s/封，可 `jam_at_position`）、
  `GET /api/letters/jobs/{jobId}/query`（真实已印封号与边界）、`POST /api/letters/jobs/{jobId}/stop`（停整作业并核范围）、
  `POST /api/letters/jobs/{jobId}/recover`（verify / reprint_unprinted / reprint_all）

错误统一为 `{"error": {"code": "...", "message": "...", ...}}`，关键 code：
`BAD_CREDENTIALS / UNAUTHORIZED / FORBIDDEN / ROLE_FORBIDDEN / VALIDATION_ERROR /
QUOTE_EXPIRED / QUOTE_SUPERSEDED / ORDER_NOT_QUOTABLE / SPEC_NOT_FROZEN / CHANGE_ALREADY_OPEN /
CANCEL_ALREADY_OPEN / FILE_INTEGRITY_FAILED / NOT_SENT_TO_CUSTOMER / REVIEW_NOT_PENDING /
ACTIVE_WORK_ORDER / ALREADY_CLAIMED / SPEC_MISMATCH / ORDER_CANCELLED / IDEMPOTENCY_CONFLICT。
个性化信件关键 code：`CSV_ENCODING / IMPORT_VALIDATION_FAILED / UNKNOWN_FIELD / MISSING_VALUE / DUPLICATE_ROW /
MAPPING_INVALID / TEMPLATE_NOT_SIGNED / TEMPLATE_CHANGED / MAPPING_CHANGED / NO_VALID_IMPORT / MANIFEST_STALE /
MANIFEST_CONFIRMATION_INCOMPLETE / PREVIEW_INTEGRITY_FAILED / PREPRESS_CHECK_REQUIRED / AUTHORIZATION_STALE /
PREVIOUS_JOB_ACTIVE / JOB_NOT_ACCEPTED / PRINT_IN_PROGRESS / LETTER_ALREADY_PRINTED /
PRINTED_BOUNDARY_MISMATCH / BOUNDARY_UNCONFIRMED / UNBOUNDED_REPRINT / LETTER_NOT_PRINTED`。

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

### 个性化信件演示路径（种子已预置 100 封）

1. 登录 **王晓明（客户）** → 顶部切到「✉️ 个性化信件」→ 打开 `LPO-…（100 封）`：查看逐封清单（同名同址两封仍是不同信件号）、点击“核对逐封清单并放行”，逐封勾选确认即可重新放行；
   改一行地址（“改地址”）→ 清单摘要变化 → 再次放行会提示 `MANIFEST_STALE`，需重新勾选确认。
2. 切换 **陈印前** → 个性化信件 → 点“生产核对（双重确认）”（放行后派发前必须做）。
3. 切换 **赵机长（车间）** → 个性化信件 → 选订单 → 「派下一作业 / 派全部计划」→ 设备面板：接受整作业（准备 30s）、印 1/20 封、模拟卡纸、查询已印封号、停机、只补未印封号；
   派发后切换 **王晓明** 取消某一封，观察一封一作业（未派 `withdrawn`）与合派（已接受 `pending` + 停机最终结果）的差异。
4. 切换 **周装封（装封）**：已印出信件可“扫码装封”，扫错标签会退回复核；客服/其他客户尝试读预览或导出均被 403。
5. 运行 `scripts/letters_scenario.py` 一键复现 3200/350 秒、撤回边界、卡纸补印、改址重确认全部 42 条断言，查看 `data/letters-scenario.json`。
