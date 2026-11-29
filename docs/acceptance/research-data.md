# 真实研究数据验收

验收前选定一个含夜盘的具体交割月合约并写明起止交易日。在目标机完成 Warehouse 采集后，记录一次真实每日自动更新、Terminal 数据页展示的数据版本号及目标分区，并在主机同版本研究清单中核对各分区来源。公开读接口返回分区键、行数与 SHA-256，来源规则见[仓库与固定版本](../warehouse/README.md#仓库与固定版本)。

## 核对短样本

在同提交的开发机准备好 Debug 构建与 Lab Python 运行时。以下 Linux 示例复用 Terminal 已登记的 Warehouse 连接，`DATASET_VERSION` 填写上一步记录的完整版本号：

```sh
build/electron-resources/python/bin/python3 -I -B tests/acceptance/research_minutes.py \
  --terminal-data "$HOME/.local/share/asterion/terminal/data" --lab-directory build/acceptance/research \
  --version "$DATASET_VERSION" --contract SHFE/rb/2027-01 \
  --first-day 2026-11-10 --last-day 2026-11-17 --minutes 5 --report build/acceptance/research/rb-2027-01.json
```

输出报告逐日列出日历开闭市、分钟分区与摘要、原始分钟及聚合周期的缺口、来源标记、零成交分钟、分钟合计量与日线成交量，时间区间两端均为北京时间的**周期结束标签**。当全部目标分区已缓存至本机时，可省略 `--terminal-data` 以同一版本离线复核。

退出码 `0` 表示合约存续期内至少覆盖一个开市日，日历、结算价与分钟覆盖齐全，逐日核算后的成交量差为零。全日零成交日允许仅有日线。报告中 `minute_coverage_complete` 表示时段完整，`volume_difference` 保留分钟合计量减日线成交量的原始差额，`unexplained_volume_difference` 为尚未解释的差额。覆盖不全或仍有量差时退出码为 `1`。

上期所结算后的期货成交量包含行权、履约后的期货自对冲。对照该日期的期货和期权原报时，可用 `--shfe-reports <目录>` 指定按官网路径保存的 `future/dailydata/kxYYYYMMDD.dat` 和 `option/dailydata/kxYYYYMMDD.dat`。脚本核对固定版本的日成交量和结算持仓，再以收盘分钟持仓加行权量减结算持仓，核算合约的自对冲量。缺原报或核算有差额时保留未解释量。临时交易时段调整按当日交易所公告核实。[上期所期货日行情口径](https://www.shfe.com.cn/reports/tradedata/dailyandweeklydata/?query_params=kx)与[期权交易管理办法](https://www.shfe.cn/regulation/exchangerules/otherrules/202606/t20260622_832190.html)

郑商所的期货日报计入期权行权形成的期货成交。用 `--czce-reports <目录>` 指向按官网 `DFSStaticFiles` 路径保存的期货日报、期权日报和期转现数量表。脚本核对该合约的日成交量与结算持仓，汇总普通和 `MS` 系列期权的行权量，再用收盘分钟持仓加行权量减结算持仓推算对冲量。两项合计与原始量差逐手核对。缺原报或当日该合约有期转现时，保留原始差额待查。[郑商所行权业务指南](https://www.czce.com.cn/cn/uploadfile/2022/08/30/20220830100545759.pdf)与[系列期权合约代码规则](https://www.czce.com.cn/cn/uploadfile/2024/11/28/20241128095743240.pdf)

## 仓单、会员持仓与库存

- 在部署主机确认 Tushare 账户对仓单、会员持仓与库存周报的积分权限，按[仓单、会员持仓与库存周报](../warehouse/README.md#仓单会员持仓与库存周报)选取有真实报告的 SHFE、INE 及其他商品交易所短区间，记录可取得的最早日期与缺失区间。
- Warehouse 采集完成后，在 Terminal“数据 → 浏览”确认新报告自动刷新且交易所筛选与页码保持不变；对照同日交易所原报核对品种、仓库、数量单位、明细与合计；会员持仓分别核对品种级与合约级记录，确认 INE 数据未混入 SHFE。
- 上期所库存周报重点核对同名仓库与厂库的 `warehouse_type`、燃料油独立品级、黄金仅存一条汇总，以及空值与零值保持原报语义。
- 记录固定版本号，通过 Lab 读取相同记录并核对 `Decimal` 精度、空值与时间字段：来源未提供发布时间时 `published_ms` 为空，`observed_ms` 为本次响应时间；重采修订后旧版本数值与观测时间保持不变。
- 核对一次真实自动更新：确认仓单、会员持仓与库存周报自动跟随已采行情补齐，且库存周报在报告日正常出现、非报告日不报日频缺口。

## 换月收益与因子输入

- 在同一固定版本上选取一次主力换月。对照交易所日报的前日持仓量核对近、远月合约，各用本合约相邻两日的收盘价复算收益，再核对跨换月窗口的 `basis_momentum`。
- 用交易所原报的品种仓单总计和会员持买、持卖排名合计复算 `receipt_change` 与 `member_net_ratio`。上期所用具名合约榜、郑商所优先用品种席位榜。原报中的分类与合计供对照。分别在收盘、来源发布、补采观测及旧期补发前后抽取读数，比较逐根读取、分钟列和日频预热。若当前版本仅含修订值，自其可知时点起使用。原值从保留原报的固定版本核对。

## 扩展到长期样本

- 分钟线至少覆盖选定品种一年及回放涉及的全部交割月，主力连续回放另须覆盖样本前一开市日的结算价与持仓量；六家交易所多年日线按实际开市日与合约存续期分别核对首末日期与中间缺口。
- 回测记录须完整保留数据版本、冻结源码、参数、运行 ID 与实际首末估值日。分别计时首次拉取与缓存复跑，核对两次运行的版本、成交明细、逐日结算、分钟排除统计与指标完全一致；性能目标见[三个循环](../product.md#三个循环)。
- 多品种分钟策略记录累计 K 线数、峰值内存、历史重放与换月耗时；多因子评价记录品种数、交易日数、因子数与完整耗时。

## 面板模型对照

- 在同一固定 Warehouse 版本上选取横跨多产业、含缺线与换月的多年主力日线，记录共同观察日数、各品种实际范围与 carry 缺测比例。
- 固定相同品种池、费用、滑点、总权重、调仓周期与留出日，横向对照 `MomentumRank`、`ContinuousMomentumRank`、`MaximumReturnRank`、`PanelRidgeRank` 与 `PanelRandomFeatureRank`；面板模型分别运行 `use_carry=false/true` 并记录训练窗口与随机种子。
- 在训练段扫描 `window`、`train`、`ridge` 与随机特征规模，再经滚动验证产出样本外记录，比较扣费收益、回撤、换手与分阶段表现；核对留出段未参与选参，且同源码、同参数、同版本复跑得到完全一致的目标与成交。
- 抽查跨品种出线不同步与主力换月的调仓日，对照策略目标、下一根可执行开盘价与实际成交，核验缺测退出与多空预算符合[内置因子与策略](../lab/catalog.md)口径。记录首次运行与缓存复跑耗时并保留运行 ID。

## 历史容量夹具

在 Linux 开发机上使用合成 K 线单独测量共享策略上下文（默认沿用 Trading 的 2 GiB 上限，可通过 `--memory-limit-mb` 调整），输出历史数组规模、峰值内存、回放、因子计算与换月耗时。复测须在同一台机器执行，期间暂停构建与其他重计算任务：

```sh
build/electron-resources/python/bin/python3 -I -B tests/lab/strategy_capacity.py --symbols 64 --bars 65536
build/electron-resources/python/bin/python3 -I -B tests/lab/strategy_capacity.py --symbols 64 --bars 131073 --history-limit 2048
```

当 `status` 为 `memory_exhausted` 时，依据 `phase` 与 `completed_bars` 定位容量边界；真实固定版本数据的长期验收按上一节执行。
