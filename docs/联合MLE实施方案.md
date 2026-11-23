# 联合 MLE 实施方案（最终版）

## 0. 一句话

在 **Fit_Everything 选出的最优寿命分布** 上，用  
**删失寿命似然 + 时序加权年故障泊松似然** 联合重估分布参数 \(\theta\)；  
代码与风险缩放 α、暴露校准、删失下采样 **完全隔离**，默认关闭，仅试点脚本启用。

---

## 1. 目标与非目标

### 1.1 目标

| 项 | 内容 |
|---|---|
| 问题 | 冻住 \(\theta\) 只调 α，改不了劣化形状，验证偏差难再明显下降 |
| 手段 | \(\hat\theta=\arg\max_\theta\bigl[\ell_{\mathrm{life}}(\theta)+\kappa\cdot\ell_{\mathrm{count}}(\theta)\bigr]\) |
| 分布 | 与现网一致：先在候选池中按 BIC 选最优分布 \(D^*\)，再只对 \(D^*\) 做联合优化 |
| 对比 | 同截止、同验证年，对照「Fit_Everything + 加权 NLL α（夹紧复核）」基线 |

### 1.2 非目标（本阶段不做）

- 不改主预测默认链路（`part_forecast_service.forecast1` 默认行为不变）
- 不上层次贝叶斯 / MCMC
- 不用验证年选分布、选 \(\kappa\)、选是否采用联合结果
- 不与 `RISK_SCALE_MODE` / 暴露校准 / 删失下采样同时开启
- 不在本阶段用联合目标重选全池分布（方案 B 留作后续可选）

---

## 2. 与其他方法的隔离设计（强制）

### 2.1 开关与互斥

| 实验 | 模块 | 联合 MLE 运行时要求 |
|---|---|---|
| 风险缩放 α | `calibration_risk_experiment.py` | `RISK_SCALE_MODE="none"`，且 `clear_risk_alpha()` |
| 暴露校准 | `calibration_exposure_experiment.py` | `MODE="none"` |
| 删失下采样 | `censor_sample_experiment.py` | `CENSOR_SAMPLE_ENABLED=False` |
| 联合 MLE | **新建** `joint_mle_experiment.py` | 默认 `JOINT_MLE_ENABLED=False` |

联合 MLE **不** 通过改 `F\to F^\alpha` 实现；它直接产出新的分布参数 \(\theta^*\)。  
α 实验继续只做「冻 θ + 调 α」；两套结果只在 **对照表** 里并排，不写进同一条运行时变换链。

### 2.2 代码落位（独立包，不侵入主服务）

```
backend/app/fit_aaron/service/joint_mle/
  __init__.py
  experiment.py          # 开关、互斥检查、clear/enable
  distributions.py       # 各分布参数盒、f/F/S（或薄封装 reliability）
  life_likelihood.py     # ℓ_life
  count_likelihood.py    # λ_y、加权泊松 ℓ_count
  optimize.py            # κ、L-BFGS-B、收敛与回退
  fit_joint.py           # 对外：给定寿命样本+年计数+暴露 → θ*

backend/app/forecast/script/imba/
  forecast_joint_mle_pilot.py   # 唯一推荐入口；写对照 Excel
```

**禁止：**

- 在 `part_forecast_service._cdf_differences` 里偷偷接联合 MLE
- 在 `calibration_risk_experiment` 里混入联合目标
- 修改 `Fit_Everything` 调用点让主链路默认走联合优化

**允许：**

- 试点脚本调用现有 `fit_curves` / `select_curve` **只取** \(D^*\) 与 \(\theta_0\)（只读初值）
- 试点脚本复用打标、上线日、小时、年故障计数、CDF 年龄缓存等 **数据与工具函数**
- 预测对比时，用「手动构造的曲线参数对象 / 本地算 \(F(t_B)-F(t_A)\)」输出联合预测，不打开 α 开关

### 2.3 运行时互斥检查（启动即断言）

```text
若 JOINT_MLE_ENABLED:
  要求 RISK_SCALE_MODE == "none" 且无 runtime α
  要求暴露校准未激活
  要求 CENSOR_SAMPLE_ENABLED == False
否则拒绝进入联合优化
```

---

## 3. 分布候选与选模规则（与现网对齐）

### 3.1 候选池

与 `part_forecast_service._PREDICTION_DISTRIBUTIONS` 一致：

- Weibull_2P / Weibull_3P  
- Lognormal_2P / Lognormal_3P  
- Gamma_2P / Gamma_3P  
- Exponential_1P / Exponential_2P  
- Loglogistic_2P / Loglogistic_3P  
- Normal_2P（可拟合；业务上可标记「仅对照，默认不采纳」）

### 3.2 本阶段选模（方案 A，推荐）

1. 寿命数据 + 现有 Aaron 打标 → `fit_curves`  
2. `select_curve`（BIC）→ 最优分布 \(D^*\)、初值 \(\theta_0\)  
3. **固定 \(D^*\)**，仅优化 \(\theta_0\to\theta^*\)（联合目标）  
4. 优化失败 / 触界异常 / 调参窗不优于基线 → **该件回退基线**（\(D^*,\theta_0\)+α 规则）

> 不做「联合目标下重扫全池再选分布」，以免与现网 BIC 口径分裂、并放大过拟合与实现量。

---

## 4. 数学模型

### 4.1 联合目标

\[
\ell_{\mathrm{joint}}(\theta)
=\ell_{\mathrm{life}}(\theta)
+\kappa\sum_{y\in\mathcal{Y}_{\mathrm{tune}}}
w_y\bigl(y_y\log\lambda_y(\theta)-\lambda_y(\theta)\bigr)
\]

实现时最小化 \(-\ell_{\mathrm{joint}}\)。

### 4.2 寿命似然（与 reliability MLE 同构）

\[
\ell_{\mathrm{life}}
=\sum_{\mathrm{failure}}\log f(t_i\mid\theta)
+\sum_{\mathrm{suspension}}\log S(t_i\mid\theta)
\]

验收：在 \(\theta=\theta_0\) 处，\(\ell_{\mathrm{life}}\) 应与库 log-likelihood **数值对齐**（允许浮点误差）。

### 4.3 加权计数似然

\[
w_y=\lambda^{T_{\mathrm{fit}}-y},\quad \lambda=0.5\ \text{（可配置）}
\]

\[
\lambda_y(\theta)=\sum_{i\in\text{窗口}y}
\mathrm{BOM}_i\cdot\bigl[F(t_{B,i}\mid\theta)-F(t_{A,i}\mid\theta)\bigr]
\]

口径必须与现预测一致：上线日、每天运行小时、窗口 \([A,B]\)、BOM。

### 4.4 平衡系数 \(\kappa\)

- 问题：寿命样本量大时 \(\ell_{\mathrm{life}}\) 淹没计数项  
- 做法：仅在调参窗选择 \(\kappa\)  
  - 初值：\(\kappa_0=\dfrac{|\ell_{\mathrm{life}}(\theta_0)|}{\max(|\ell_{\mathrm{count}}(\theta_0)|,\varepsilon)}\)  
  - 再在 \(\{\kappa_0/10,\kappa_0,\kappa_0\cdot10,\ldots\}\) 小网格上，按 **调参窗** WAPE 或加权 NLL 选 κ  
- **验证年不得参与选 κ**

### 4.5 优化

- 优化器：`scipy.optimize.minimize(..., method="L-BFGS-B")`  
- 边界：尺度/形状 \(>0\)；3P 的 \(\gamma\) 合法下界（≥0 且不超过业务最小失效年龄等）  
- 初值：\(\theta_0\)（BIC 最优拟合）  
- 失败定义：不收敛、触非法界、\(\lambda_y\) 全零异常、联合后调参分明显恶化 → 回退基线  

---

## 5. 时间协议（盲测，与 α 网格一致）

| 角色 | 窗口 | 是否进入联合目标 |
|---|---|---|
| 拟合截止 | 例如 `FIT_CUTOFF=2025-01-01` | 寿命样本截止 |
| 调参年 \(\mathcal{Y}_{\mathrm{tune}}\) | 如 2019–2024 | ✅ 进 \(\ell_{\mathrm{count}}\)、选 κ、是否优于基线 |
| 验证年 | 如 2025 | ❌ 只评一次，不调参 |

基线对照（并行、隔离运行）：

- 同一 `FIT_CUTOFF`、同一 \(D^*,\theta_0\)  
- 加权 Poisson NLL + 夹紧复核门槛得到 α（现有脚本逻辑）  
- 验证年输出基线预测与偏差率  

联合臂：

- \(D^*,\theta^*\)，预测时 **α≡1**（本阶段不叠 α）  
- 验证年输出联合预测与偏差率  

---

## 6. 采用规则（按部件）

对每个部件：

1. 得到基线：\((D^*,\theta_0,\alpha_{\mathrm{online}})\)  
2. 得到联合：\((D^*,\theta^*,\kappa^*)\)（失败则跳过）  
3. **仅看调参窗**：若联合的调参 WAPE（或加权 NLL）不优于基线（同窗、同口径），则该件 **不采用** 联合  
4. 验证年：无论是否采用，都输出两列对照，便于复盘  

全型号默认策略：`adopt_joint = False`，仅试点名单或调参窗门控为真时采用。

---

## 7. 实施阶段

### 阶段 A — 单件打通（正确性）

- 选 1 个高偏差件（如 271 ACU）  
- \(D^*=\) 该件 BIC 最优（不限 Weibull）  
- 对齐 \(\ell_{\mathrm{life}}(\theta_0)\) 与库  
- 跑通 L-BFGS-B，出调参/验证对照表  

### 阶段 B — κ 与门控

- 自动 κ 网格（调参窗）  
- 实现「调参不优于基线则回退」  
- 扩到同型号 3～5 个问题件  

### 阶段 C — 分布覆盖

- 按池补齐 2P 全部分布的参数盒与 \(f/F/S\)  
- 3P：可优化，但失败必回退；Normal_2P 默认不采纳  

### 阶段 D — 批量试点脚本

- `forecast_joint_mle_pilot.py` 支持多型号配置  
- 只写对照 Excel，不改主服务默认  

### 阶段 E —（可选）主链路挂载

- 仅当试点证明稳定增益后，再增加显式 API，例如 `fit_mode="joint_mle"`  
- 默认仍为现网 Fit_Everything；联合失败回退基线  
- 仍保持与 α/暴露/删失开关互斥  

---

## 8. 试点脚本输出（建议）

文件示例：

`{MODEL}_{CONFIG}_联合MLE对照_FIT{FIT_CUTOFF}.xlsx`

| Sheet | 内容 |
|---|---|
| 阅读说明 | 隔离开关状态、κ 规则、盲测协议 |
| 参数对照 | 分布、θ₀、θ\*、κ、是否采用、回退原因 |
| 调参逐年 | 年、实际、基线预测、联合预测 |
| 验证对照 | 实际、基线(α)预测与偏差、联合预测与偏差 |
| 收敛日志 | 成功/失败、迭代、触界 |

---

## 9. 验收标准（务实）

- ✅ 互斥开关生效；主链路默认行为不变  
- ✅ \(\theta_0\) 处寿命似然与 reliability 对齐  
- ✅ 验证年盲测；联合不偷看验证年调参  
- ✅ 相对基线：问题件验证 \|偏差率\| 或 WAPE **有稳定改善**；未改善件自动回退  
- ❌ 不以「全部件验证 ≤±20%」作为本阶段是否成功的唯一门槛  

---

## 10. 后续升级（本方案成功之后）

1. 可选：联合目标下重选分布（方案 B）  
2. 可选：θ\* 后再加安全带内薄 α（第二层水平校准）  
3. 若仍存在强队列异质：再上 **分层层次贝叶斯**（独立实验包，同样隔离）  

---

## 11. 开发清单（按优先级）

1. ~~新建 `joint_mle/` 包 + `experiment.py` 互斥开关（默认关）~~ ✅  
2. ~~`life_likelihood` / `count_likelihood` / `optimize` / `fit_joint`~~ ✅ 骨架已落地  
3. ~~`forecast_joint_mle_pilot.py`：BIC 最优分布 → 联合 → 验证对照 Excel~~ ✅  
4. 跑通单件试点，核对 \(\ell_{\mathrm{life}}(\theta_0)\) 与库 log-likelihood  
5. 扩问题件；需要时再并排对照「加权 NLL α」基线列  
6. 与 `全局风险缩放校准算法.md` 互链：标明二者互斥、不可同开  

代码位置：

- `backend/app/fit_aaron/service/joint_mle/`
- `backend/app/forecast/script/imba/forecast_joint_mle_pilot.py`  

---

## 12. 结论

| 问题 | 答案 |
|---|---|
| 最终方法 | **BIC 最优分布上的联合 MLE**（方案 A） |
| 如何隔离 | 独立包 + 默认关 + 与 α/暴露/删失互斥 + 不改主服务默认 |
| 如何降偏差 | 改 \(\theta\) 形状/尺度，而不是只调 α |
| 如何不翻车 | 调参窗门控 + 失败回退基线 + 验证年盲测 |

**推荐开工入口：** 阶段 A → `forecast_joint_mle_pilot.py` 单件打通，确认隔离与似然对齐后，再扩件扩分布。
