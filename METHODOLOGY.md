# Methodology & Technical Architecture

The **Macro Intelligence Platform** traces business cycle regimes and projects 3-to-9 month forward trajectories using a 2D state-space representation and an out-of-sample validated three-signal consensus engine.

---

## 1. The 2D State-Space Framework

Economic leading indicators (such as the OECD Composite Leading Indicator) are mapped into a two-dimensional state space:

1. **$X$-Axis (Economic Health)**:
   $$X = 100 + \frac{I_t - \mu_{36}}{\sigma_{36}}$$
   Measures the normalized level of economic output relative to its 36-month rolling trend. Centered at 100.

2. **$Y$-Axis (Economic Momentum)**:
   $$Y = 100 + \frac{\Delta I_t - \mu_{\Delta, 36}}{\sigma_{\Delta, 36}}$$
   Measures the 1-month rate of change ($\Delta I_t = I_t - I_{t-1}$) normalized over a 36-month rolling window.

### The Four Regimes (Quadrants)

| Quadrant | Level ($X$) | Momentum ($Y$) | Economic Phase |
|---|---|---|---|
| **Expansion** | $\ge 100$ | $\ge 100$ | Above-trend growth accelerating |
| **Slowdown** | $\ge 100$ | $< 100$ | Above-trend growth decelerating |
| **Contraction** | $< 100$ | $< 100$ | Below-trend growth contracting |
| **Recovery** | $< 100$ | $\ge 100$ | Below-trend growth troughing & turning up |

---

## 2. Three-Signal Consensus Engine

Forward projections combine three independent forecasting signals:

$$\mathbf{P}_h = w_{\text{mom}} \cdot \mathbf{S}_{\text{momentum}}(h) + w_{\text{ana}} \cdot \mathbf{S}_{\text{analogue}}(h) + w_{\text{macro}} \cdot \mathbf{S}_{\text{macro}}(h)$$

Where:
- **Signal 1: CLI Momentum Extrapolation ($w_{\text{mom}} = 0.40$)**: Extrapolates recent velocity with exponential mean-reversion decay ($\gamma = 0.85$ per month) back toward trend.
- **Signal 2: Historical Analogue Consensus ($w_{\text{ana}} = 0.35$)**: Finds the $K=3$ most similar historical 2D trajectory segments (weighted by Euclidean distance on $X/Y$ and macro Z-scores) and computes the similarity-weighted average path taken historically.
- **Signal 3: Macro Driver Forward Signal ($w_{\text{macro}} = 0.25$)**: Walk-forward centered L2 Ridge regression ($\alpha = 10.0$) trained strictly on prior history using $X$, $Y$, and auxiliary macro Z-scores (Core Industries, CPI, Yield Spread, Real Policy Rate).

Weights are dynamically re-normalized across active non-fallback signals when any signal falls back to persistence.

*Out-of-sample rolling backtesting (2007–2026, 229 months) confirmed the three-signal consensus achieves **71.2% full-sample** (**68.2% held-out** 2019–2026) 6M quadrant accuracy on India and **55.0% full-sample** (**54.1% held-out**) on real US macro data.*

---

## 3. Forecast Conviction & Calibration

Headline conviction score (bounded to $[15\%, 95\%]$) combines active-signal quadrant agreement, historical analogue similarity adjustment, and horizon decay ($\alpha = 0.15$ per month, corresponding to $3.0$ percentage points per month after month 1):

- **3-signal agreement**: $72\%$ (unanimous), $54\%$ (2/3 majority), or $32\%$ (split) base conviction
- **Analogue similarity adjustment**: $+0.25 \times (\bar{S}_{\text{analogue}} - 70)$
- **Horizon decay**: $-20\alpha \cdot (h - 1)$
- **Top-quartile conviction accuracy**: India top-quartile conviction signals achieve **98.2% realized quadrant accuracy** ($N=55$).

---

## 4. Empirical Statistical Significance

Model performance on the primary 6M India benchmark is verified against the persistence baseline ($X_t, Y_t \to X_{t+6}, Y_{t+6}$):

- **McNemar's Test for Classification Accuracy**: $\chi^2 = 29.26$, $p = 6.33 \times 10^{-8}$ ($p < 0.01$, highly statistically significant).
- **Diebold-Mariano Test for Continuous Error**: $DM = 5.07$, $p = 3.94 \times 10^{-7}$ ($p < 0.01$, highly statistically significant).
