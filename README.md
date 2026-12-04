# 中药材种植溯源管理平台

种植户、质检员和采购商协作管理中药材从种源选育、田间管理、采收加工到流通溯源的全链条数据，确保每批药材可追溯至具体地块与农事操作。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 种源管理 | `seed_source` | 种源档案 | 品种名称、种源产地、供应单位 |
| 地块台账 | `plot` | 种植地块 | 地块编号、面积亩数、土壤类型 |
| 农事记录 | `cultivation` | 农事台账 | 操作类型、操作日期、使用农资 |
| 农药施用 | `pesticide` | 施药记录 | 农药名称、稀释倍数、施用面积 |
| 施肥管理 | `fertilizer` | 施肥记录 | 肥料名称、施用量、施用方式 |
| 灌溉排涝 | `irrigation` | 灌溉记录 | 灌溉方式、用水量、灌溉时段 |
| 生长观测 | `growth` | 观测记录 | 观测日期、株高厘米、叶片数 |
| 采收记录 | `harvest` | 采收批次 | 采收日期、采收部位、鲜重公斤、撤销状态 |
| 产地加工 | `processing` | 加工记录 | 加工方法、加工日期、成品名称、耗用鲜料公斤、原称重凭证 |
| 鲜料撤销回执 | `fresh_receipt` | 鲜料撤销回执 | 关联采收批次、撤销状态、已用鲜料公斤、核对状态 |
| 鲜料撤销补报 | `fresh_supplement` | 补报申请 | 关联成品、疑似受影响箱、无争议箱、称重回执状态、交班状态 |
| 质量检测 | `quality_test` | 检测报告 | 检测项目、检测标准、检测结果 |
| 仓储管理 | `warehouse` | 入库记录 | 批次编号、入库数量、仓储条件 |
| 溯源码 | `trace_code` | 溯源码 | 溯源码号、关联批次、生成日期 |
| 认证管理 | `certification` | 认证档案 | 认证类型、认证机构、发证日期 |
| 采购订单 | `purchase` | 订单 | 采购商、药材品种、订购数量 |
| 出库发运 | `shipment` | 发运单 | 发运批次、承运单位、发运日期 |
| 退货处理 | `return_order` | 退货单 | 退货原因、退货数量、申请日期 |
| 行情监测 | `price_trend` | 行情数据 | 药材品种、市场报价、报价日期 |
| 产量年报 | `annual_output` | 年报统计 | 统计年度、总产量公斤、平均亩产 |

## 鲜料撤销流转

采收办理撤销时会区分两种状态，并自动签发一张鲜料撤销回执：

- **鲜料未加工**：撤销时该批次没有已切制鲜料，回执状态直接为「无需补登」。
- **鲜料已加工**：撤销前已经切制过鲜料，回执状态为「待核对」，须由产地加工凭回执补登。

之后按下面的顺序推进（详见 `app/services/processing.py`、`fresh_receipt.py`、
`fresh_supplement.py`）：

1. 产地加工「凭回执补登」撤销前用掉的鲜料，必须绑定原称重凭证；同一笔只生成原加工回执，
   补登的加工时间晚于撤销时间的不计入原批次。
2. 撤销之后才开始切制的，不得写入原批次的有效加工。
3. 原称重回执未回传前允许「登记现场发现」，但未经核对的重量不计入受影响成品。
4. 补登班次「提交复核」后申请进入「待证」；随后称重补传，原补报申请转为「可确认」并记录实际锁定的箱。
5. 班长交班：复核已提交而称重未回传时，只能先放行该车无争议箱，整张交班仍等本次复核；
   疑似受影响的箱在称重回传前不能交给车队。
6. 复核确认后回执才能核对受影响成品；撤销只针对原采收编号，同地块其他采收照常加工。

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。
