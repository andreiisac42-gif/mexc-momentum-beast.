# Termux: Bybit Demo rollout

This guide is for the separate Bybit Demo executor. MEXC Paper is a different
runtime. Never use Mainnet credentials here.

## 1. Prepare Termux

Use a current Termux installation and Python 3.11 or newer:

```bash
pkg update
pkg install -y python git
cd "$HOME"
git clone https://github.com/andreiisac42-gif/mexc-momentum-beast..git
cd 'mexc-momentum-beast.'
python -m pip install --upgrade pip
python -m pip install -e .
python -m compileall -q src
python -m unittest discover -s tests -v
python -m mexc_beast status
```

If the repository already exists, update it with `git pull --ff-only` from
the approved branch instead of cloning a second copy. Do not copy the
`.env` file into the repository.

## 2. Store Demo credentials outside the repository

Create a **system-generated HMAC** API key while Bybit Demo Trading mode is
active. Enable only the permissions required for Demo derivatives trading;
do not enable withdrawals. RSA keys are not supported by this client.

The expected private file is:

`$HOME/.config/mexc-momentum-beast/.env`

Create the directory and protect it:

```bash
mkdir -p "$HOME/.config/mexc-momentum-beast"
chmod 700 "$HOME/.config/mexc-momentum-beast"
nano "$HOME/.config/mexc-momentum-beast/.env"
```

Enter exactly these two lines in the editor, replacing the placeholders with
the matching Demo key pair:

```dotenv
BYBIT_DEMO_API_KEY=YOUR_DEMO_API_KEY
BYBIT_DEMO_API_SECRET=YOUR_DEMO_API_SECRET
```

Save and exit, then run:

```bash
chmod 600 "$HOME/.config/mexc-momentum-beast/.env"
```

Never paste credentials into ChatGPT, GitHub issues, source code, shell
history, screenshots, or reports. Never use a Mainnet key. If a key was ever
exposed, revoke it at the exchange.

## 3. Verify connectivity without trading

Run the read-only diagnostic first:

```bash
python -m mexc_beast.bybit_demo
```

It checks authentication, account balance, positions, and open orders. It
does not place, amend, or cancel orders. Stop if any check fails, if the key
is not explicitly a Demo key, or if the reported account is not the intended
Demo account.

Then run the Demo executor in plan-only mode for five minutes:

```bash
python -m mexc_beast.bybit_demo_runner --duration-seconds 300 --interval-seconds 30
```

Without both explicit order flags, this mode must not submit orders. Review
the candidate/rejection output and confirm the risk state is healthy.

## 4. First bounded Demo execution

Only after the read-only and plan-only checks succeed, the first controlled
run is limited to two entry attempts, at most 50 USDT notional per entry, and
30 minutes:

```bash
python -m mexc_beast.bybit_demo_runner \
  --enable-demo-orders \
  --confirm-demo-only \
  --max-demo-orders 2 \
  --max-demo-notional-usdt 50 \
  --duration-seconds 1800 \
  --interval-seconds 30 \
  --position-check-interval-seconds 1
```

This is still an order-capable run. It can open Demo positions. Monitor it
while running. Do not launch a second instance against the same state files.
If the process is interrupted, inspect the exchange positions and bot state
before restarting; do not delete state files to bypass reconciliation.

The executor is pinned to `https://api-demo.bybit.com`. Both explicit flags
are required. The risk planner also enforces position, exposure, loss,
drawdown, fee, slippage, and exchange protection checks. These controls do
not guarantee profit or eliminate execution risk.

## 5. Review results

After the run, collect:

```bash
python -m mexc_beast.bybit_demo_runner --history --history-limit 50
python -m mexc_beast.bybit_demo_runner --learning-report
```

Keep the `reports/` directory and its JSON state/journal files. They contain
position reconciliation and verified learning history. Review exchange-side
closed PnL, fees, funding, active positions, and protective Stop Loss/Take
Profit orders; compare those records with the local reports.

A successful startup or a profitable short sample is not proof of a robust
strategy. Require repeated, longer Demo observations and review worst
drawdown, net PnL after fees/funding, order failures, and recovery behavior
before considering any further increase in limits. Mainnet trading is not
part of this procedure.
