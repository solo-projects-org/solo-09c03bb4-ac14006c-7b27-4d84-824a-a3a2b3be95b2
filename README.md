# 集团内部销售 · 逐级抵销核对台（Flask + SQLite）

集团会计关账时，对内部销售往来按**组织层级逐级核对**：每笔交易按买卖双方公司的
**最近共同上级（LCA）**确定在哪一级抵销；双方入账金额一致才列入抵销，缺报 / 不符
列为待核，可按交易号补报或更正。支持组织树调组换版——换树期间继续按原树报账查账，
新树生效时各级底表在一个事务内整版切换，失败自动回滚继续按原树出数。

## 功能一览

- **两份 CSV 上传**：组织树（`node_id,node_name,parent_id,node_type`）与往来凭证
  （`txn_no,txn_date,seller_id,buyer_id,seller_amount_fen,buyer_amount_fen,memo`），
  兼容常见中文表头（交易号 / 组织编码 / 上级编码 / 卖方金额(分) 等），兼容 UTF-8-BOM / GBK。
- **一方缺报与按交易号补报 / 更正**：金额按“分”整数存储；网页表单以“元”录入并换算；
  CSV 按交易号合并（非空字段覆盖，补报文件可只带交易号 + 缺失金额）；每次保存留
  `voucher_events` 审计事件，重复上传幂等。
- **逐级核对与归属**：
  - `eligible`：双方金额相等 → 可抵销，归属 LCA 节点；
  - `missing`：一方 / 双方金额为空 → 缺报待核（仍按 LCA 归到对应层级）；
  - `mismatch`：金额不等 → 不符待核（记录差额，仍按 LCA 归属）；
  - `unknown_org`：买卖方不在当前树版本 → 组织缺失待核。
- **组织详情页**：选一个组织，看「本级明细」（LCA 恰为本节点）、四张汇总卡
  （本级可抵销 / 含下级抵销合计 / 本级待核 / 含下级待核）、直接下级各级底表、
  含下级全部交易；面包屑可逐级钻取。
- **各级底表总表**：`/tree` 展示每个节点的本级笔数/金额、本级待核、含下级合计。
- **组织树版本化与调组**：
  - 上传新树只生成 `staged` 版本并做结构 + 记账公司保留校验，**不影响现网出数**；
  - 暂存期间所有页面 / API 仍读当前生效树，报账补报即时重算原树底表；
  - 点「生效换版」在**单个 SQLite 事务**内：重新校验 → 用截至当时最新凭证生成新树
    全部 `recon_txn` / `recon_node` 底表 → 旧版置 archived、新版置 active、翻转指针；
  - 校验 / 切换失败 → 回滚，生效指针与原底表不动，页面明确提示“继续按原树出数”；
  - 新树缺少任何已记账公司（凭证中出现过的编码）一律拒绝生效，落实“更换组织树须
    保留记账公司”；凭证与 `bookkeeping_companies` 登记簿独立于树，换版不删数据；
  - **恢复归档树**：在版本页对已归档版本点「恢复生效」——沿用该归档树组织结构，
    **另起新版本号**（`restored_from_version_id` 记录来源）在该版下生成全套各级底表
    后生效；恢复版计入切换前已入库的全部补报 / 更正。归档版本自身 `recon_txn` /
    `recon_node` 一行不重建，因此旧版链接 `/org/<node>?v=<旧版号>` 仍显示归档时点的
    明细与合计；恢复切换期间现行底表照常可查、报账照常可提交；
  - 恢复前置校验：切换时点凭证所用的公司必须全部仍在归档树中，缺失则拒绝恢复
    （422 / 页面错误提示），继续按现行底表出数，且不产生本次恢复版；
  - 旧版本底表保留，`/org/<node>?v=<version_id>` 可按原树（或预览待生效树）查账。
- **JSON API**：`/api/overview`、`/api/versions`、`/api/org/<node>`、`/api/vouchers`、
  `/api/tree/upload`、`/api/tree/activate/<id>`（对 archived 版本即“恢复”，返回
  `restore=true` 与 `active_version_id`=新恢复版号）、`/api/vouchers/upload`、`/healthz`。

## 快速开始（Docker Compose，推荐）

```bash
# 在项目根目录
docker compose up --build -d
# 首次启动容器入口会自动执行 scripts/load_samples.py --if-empty，
# 载入 samples/org_tree_v1.csv + samples/vouchers_2026-11.csv（V1 生效，9 笔凭证）
# 浏览器打开 http://localhost:8000
docker compose logs -f web
```

数据保存在 compose 命名卷 `recon-data`（容器内 `/app/data/recon.db`）。
重新播种演示数据（会清空当前库）：

```bash
docker compose exec web python scripts/load_samples.py --reset
# 可选：同时把调组树 V2 暂存（不生效）
docker compose exec web python scripts/load_samples.py --reset --stage-adjust
```

一键跑「调组中补报 + 恢复归档树」端到端试跑（72 项断言，见 `交付报告.md`）：

```bash
docker compose exec web python scripts/demo_flow.py --base http://127.0.0.1:8000 \
  --samples /app/samples
# 或在宿主机（已映射 8000 端口）：
bash scripts/demo_walkthrough.sh
```

## 本地直接运行（无 Docker）

```bash
python3 -m pip install --user -r requirements.txt   # 或建 venv 后安装
python3 scripts/load_samples.py --reset             # 播种样例到 ./data/recon.db
python3 run.py                                      # http://127.0.0.1:8000
# 另一个终端：
bash scripts/demo_walkthrough.sh
python3 -m unittest discover -s tests -v            # 16 个测试
```

环境变量：`DB_PATH`（SQLite 路径，默认 `./data/recon.db`）、`PERIOD_MONTH`（默认
`2026-11`，单月数据）、`SECRET_KEY`。

## CSV 格式

### 组织树 `samples/org_tree_v1.csv`

| 列 | 说明 |
|---|---|
| `node_id` | 组织 / 公司编码，唯一，如 `C1002` |
| `node_name` | 名称 |
| `parent_id` | 上级编码；根节点留空（`0/ROOT/无` 也视为根） |
| `node_type` | 可选：`group/region/center/company/org` |

要求：恰好一个根、上级必须存在、无环路；生效 / 恢复时所有凭证买卖方编码必须在树中。

### 往来凭证 `samples/vouchers_2026-11.csv`

| 列 | 说明 |
|---|---|
| `txn_no` | 交易号（主键，补报 / 更正都按它合并） |
| `txn_date` | 日期，可选 |
| `seller_id` / `buyer_id` | 卖方 / 买方公司编码 |
| `seller_amount_fen` / `buyer_amount_fen` | 各自入账金额，**单位分（整数）**；留空 = 该方缺报 |
| `memo` | 备注，可选 |

补报样例 `samples/vouchers_supplement.csv` 演示三种情形：`TX20261106` 买方补报
8,800,000 分、`TX20261107` 买方更正为 500,000 分、`TX20261108` 卖方补报 2,300,000 分。
恢复演示样例：`vouchers_restore_window.csv`（恢复窗口内新增交易）、
`vouchers_restore_bad_company.csv`（录入归档旧树没有的公司，触发恢复拒绝）。

调组样例 `samples/org_tree_v2_adjust.csv`：把 `C1002 杭州制造有限公司` 的上级从
`GHD-M 华东制造中心` 改为 `GHN-M 华南制造中心`（14 个节点全部保留）。
另有 `org_tree_bad_cycle.csv`（C1001↔C1002 环路）与
`org_tree_bad_missing_company.csv`（删掉已记账公司 C2003）两个失败样例。

## 调组演练的数字脉络（2026-11 样例）

初始 V1 下 9 笔中 6 笔金额一致（合计 79,850,000 分 = 798,500.00 元），T6 买方缺报、
T8 卖方缺报、T7 金额差 1,000 分。调组树 V2 暂存期间补报 T6 后，原树立即变为
7 笔 / 88,650,000 分，且 T1 仍归 `GHD 华东大区` 本级。

生效 V2（C1002 南迁）后层级重排，集团总额不变：

- `TX20261101`（C1001→C1002，12,500,000 分）LCA 由 **GHD 上移到 G00 集团总部**；
- `TX20261104`（C1002→C2003，15,800,000 分）LCA 由 **G00 落到 GHN-M 华南制造中心**；
- G00 本级可抵销 2 笔 / 44,500,000 分；GHN-M 本级 2 笔 / 24,600,000 分；
  华南大区含下级 4 笔 / 39,950,000 分；华东含下级仅 T5 4,200,000 分。

再更正 T7、CSV 补报 T8 后，9 笔全部可抵销，全集团合计 **91,450,000 分 = 914,500.00 元**。
切换后仍可通过 `/org/GHD?v=1` 查看 V1 旧底表（T1 当时仍在 GHD 本级）。

### 恢复归档树演示

在 `/tree/versions` 对已归档的 V1 点「恢复生效」：

- 生成恢复版（如 V#5，`restored_from_version_id=1`），沿用 V1 组织结构（T1 回 GHD
  本级），并按恢复时点全部凭证重算——已计入归档后补报的 T6、更正的 T7、补报的 T8，
  故恢复版 9 笔 / 91,450,000 分，G00 本级 48,300,000 分、含下级 91,450,000 分；
- 旧版链接 `/org/G00?v=1` 仍为归档时点快照：47,800,000 分、T7 待核，
  `/org/GHD-S?v=1` 仅 T5 4,200,000 分、T8 待核（不会出现归档后才补的金额）；
- 恢复期间现行底表可继续查询 / 报账；恢复失败（归档后入库了旧树没有的公司 C3001，
  见 `samples/vouchers_restore_bad_company.csv`）返回 422 且生效指针不动、不生成恢复版。

## 目录结构

```
app/
  __init__.py        # 应用工厂、过滤器注册
  wsgi.py / run.py   # gunicorn 入口 / 本地开发入口
  db.py              # SQLite schema、请求连接、meta
  formatting.py      # 分 <-> 元
  routes.py          # 页面路由 + JSON API
  services/
    tree.py          # CSV 解析(中英文表头/编码)、树校验、LCA
    recon.py         # 分类、各级底表计算、版本快照、查询视图
    vouchers.py      # 凭证合并导入、网页保存、事件留痕、公司登记簿
    versions.py      # 树版本暂存 + 事务内原子生效/失败回滚
  templates/ static/ # Jinja 页面与样式
samples/             # V1/V2/坏树/初始凭证/补报 CSV
scripts/
  load_samples.py    # 样例播种（--reset/--if-empty/--stage-adjust）
  demo_flow.py       # 端到端 HTTP 试跑（调组补报 + 归档树恢复/恢复失败）
  demo_walkthrough.sh# 一键等待 + 试跑包装
  docker-entrypoint.sh
tests/test_app.py    # 16 个 unittest（纯逻辑 + Flask 测试客户端全流程 + 恢复语义）
Dockerfile / docker-compose.yml / requirements.txt
交付报告.md          # 功能清单、实测结果、待完成事项
```

## 设计与边界说明

- 单月数据：`meta.period_month` 标记核对期间；所有凭证挂同一期间。
- 金额全程整数分；页面元值用 `Decimal` 换算，避免浮点误差。
- 底表分版本物化（`recon_txn` / `recon_node` 按 `version_id`）：生效换版是
  “先整版生成、再翻指针”的单事务；凭证写入后只重建**当前生效版本**底表；
  历史版本快照保留用于按原树查账。**恢复归档树不就地重建该版号**，而是复制组织结构
  到新版本号后生成底表，旧版号快照永久不变；写锁内会复核凭证指纹，锁等待期间新入库
  的补报 / 更正会在锁内重算计入恢复版。
- 本工具为关账核对辅助：不做会计分录、不连接总账；抵销分录仍需在 ERP / 合并报表
  系统中按本工具给出的层级与金额落账。
