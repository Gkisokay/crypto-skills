# crypto-skills

Free AI skills for checking crypto yourself, by [@gkisokay](https://x.com/gkisokay).

Everyone calls out scams, but few people check the chain for themselves. These tools let you check a coin before you buy it. They
read the token's transactions from the blockchain through public RPC endpoints, so you see what the chain says, not what the chart
or the caller says. Pool addresses, prices and liquidity figures come from DexScreener, and holder counts from GeckoTerminal.

New skills go out by email first: **[sign up on Substack](https://substack.com/@gkisokay)** (free).

**Start with [SETUP.md](SETUP.md):** the free keys, how to save and check them, and how to use your AI agent for any
onchain question once they're set.

## Skills

Each skill folder is self-contained (code + docs), so new skills can be added beside `launch-check/`.

| Skill folder | What it does | Run from repo root | Tests |
|---|---|---|---|
| `launch-check/` | Checks a fresh token's launch: creator, early buyers/funders, bundle patterns, liquidity control/pulls (EVM), FDV mismatch, holders | `python3 launch-check/launch_check.py <address>` | `python3 -m unittest discover -s tests -q` |
| `cluster-map/` | Which top holders are probably one person or team, and where their money went after launch (Base, Robinhood Chain, Solana) | `python3 cluster-map/cluster_map.py <address> --chain base` | same |

## launch-check

Paste a token address, get back:

- **The creator wallet** (the wallet that sent the token's first mint transaction) and how much of the supply it still holds
- **Who bought in the first 3 minutes**, and whether one wallet (or the creator) funded several of them. That's
  how a bundled launch looks onchain.
- **Timing bundles:** flags likely bundles when several wallets buy near-identical sizes within seconds of trading
  opening, even if funding links are hidden.
- **Real FDV vs DexScreener's FDV.** A big gap usually means the two are counting different supplies (for example
  burned tokens still being counted).
- **The top holders, labeled** pool, burn, contract or person, so a liquidity pool doesn't get mistaken for a whale
- **Liquidity control and removals (EVM chains, Uniswap v2/v3/v4-style pools):** flags when one plain wallet
  (including the creator) controls most removable liquidity, and reports which wallet removed liquidity and how soon
  after launch; v4 amounts are reported as a share of the pool's liquidity units.
- **A one-line verdict** on line 2: the main risk in plain words, picked from the red flags.
- **Snipers vs bundles:** early buyers with 1,000+ past transactions are called sniper bots; fresh wallets that buy
  together are a likely bundle.
- **Wallet farms:** 20+ plain wallets holding near-equal slices of the supply, with a one-hop funder sample.
- **Creator history and exit:** how many other coins the creator wallet launched, how they're doing now, and when the
  creator sold or moved its tokens after launch.
- **Creator network:** follows the newest 40 sent transactions per wallet to look for repeated fee-claim calls, fees
  sent back to creator or early-buyer funders, and contracts deployed or controlled by that funding network
  (including owner and timelock roles when readable).
- **Dump explainer:** for the largest 30%+ peak-to-trough fall in the last seven days, reports who sent tokens into
  listed pools or known routers, the sold-volume share from creator-network wallets, funded clusters, other early
  buyers and everyone else, seller concentration, and liquidity removals in the same window. A 50%+ combined insider
  share gets the stable `DUMP_BY_INSIDERS` flag; smaller shares do not change the verdict.
- **Contract traps (EVM):** a simulated sell (honeypot, sell tax), owner-only mint, blacklist and pause functions, and
  upgradeable proxies. **Token traps (Solana):** mint and freeze authority, and Token-2022 extensions that can block
  transfers or take fees.
- **Fake market cap:** FDV far above what the liquidity supports.
- **Copycat names:** same name or ticker as a bigger, older coin.
- **Solana liquidity pulls** from PumpSwap, Meteora and Raydium CPMM pools.

launch-check is built for coins in their first 7 days. On older EVM coins, the CLI automatically runs the launch,
creator, funder and holder checks (creator's share, funder clusters, labeled holders). It reads the coin's whole
history, so it takes minutes; the liquidity checks stay skipped. When DexScreener provides the coin's age, add
`--quick` to skip those slow history checks; supply/FDV, serial-launcher, holder-summary/pattern, copycat and
contract-trap checks still run. The old `--any-age` flag is still accepted but is no longer needed. Solana always
scans its capped launch window, including liquidity-pull checks, so `--quick` does not change the Solana path.

Independent EVM stages run in parallel once their inputs are ready. They share one RPC in-flight cap and, on
Elysium, one request pacer. On slow or free RPCs, a stage can therefore use its time budget sooner than it would
alone; it returns a partial result with a couldn't-check line, never a silent omission. The tool gives creator
history up to 45 seconds, which can find more prior launches. Its follow-up DexScreener metrics fetch has a separate
15-second budget, so slow or rate-limited metrics can be reported unavailable. It gives serial-launcher 45 seconds
by default
(`--deep` raises that to 120 seconds); Agora candidate fetching gets at most 15 seconds,
so the serial result can be marked partial. `--no-serial` skips it with an explicit couldn't-check line. While deeper checks run, the CLI prints an `Early LP/contract look:` line that never
claims the whole coin has no red flags; the final report recomputes the full verdict after bundles, early buyers,
holder patterns and the funder-dependent stages finish. `--timings` prints per-stage wall time, RPC calls and rate
limits. Holder replay keeps every transfer through 150,000. On keyed RPCs, the replay cap is 500,000 instead of
150,000, so coins in that range get the full holder checks instead of only the summary; beyond
150,000 it retains creator/mint, launch-window and latest-24-hour entries plus the full balances and wallet-flow
aggregates those checks need. The latest-24-hour cutoff uses the chain's current block time. Public RPCs keep the
150,000 cap.

Couldn't-check setup advice is chain-specific: Ethereum, Base, BNB and HyperEVM name `PUBLICNODE_TOKEN`;
Robinhood Chain and Elysium name `RPC_ROBINHOOD` or `RPC_ELYSIUM`; Solana names `HELIUS_API_KEY` where applicable.
This is an intentional wording change from reports that suggested PublicNode on unsupported chains.

It will never tell you a coin is "safe". The best it can say is that these checks found no red flags.

### What it doesn't check (yet)

- Contract traps the sell simulation can't reach: it runs on Uniswap v2 and PancakeSwap v2 pairs against the wrapped
  native coin (Ethereum, Base, BNB Chain, Robinhood Chain), and owner functions are found by selector, so a renamed
  function is missed.
- Aerodrome and other non-Uniswap pool designs, and any pool DexScreener doesn't list.
- **Who controls Solana pool liquidity.** Pulls from PumpSwap, Meteora and Raydium CPMM pools are checked; who could
  pull them isn't.
- Fake volume (a few wallets trading back and forth): planned for v2.1.
- Who is behind a wallet. A "person" is any plain wallet, which can be a bot or an exchange; smart-contract wallets
  (Safe, Coinbase Smart Wallet) are labeled "contract".
- Dump-explainer amounts are gross token sends, not sale proceeds or net positions. Its window is the largest
  seven-day drop and its hourly-candle endpoints are approximate. It only sees listed pools and known routers, and
  its creator-network, funded-cluster and early-buyer classes depend on those earlier checks having run. The bounded
  EVM stage stops after 90 seconds or 1,200 calls and reports one "couldn't check" line rather than treating partial
  data as clean. Solana dump sellers are not checked yet because the current bounded reader cannot list arbitrary
  seven-day trades.
- Creator-network history is capped at the newest 40 sent transactions for the creator and its first two funder hops,
  the newest 20 for up to six funded wallets, and one extra hop from those wallets. It has one 150-second budget per
  report and stops at 6,000 EVM RPC calls or 80 Solana RPC calls, so it can add up to 150 seconds to an EVM report.
  EVM history needs an archive RPC with historical nonce state; without it the card says it couldn't check. Labels such as
  "likely a bridge, relay or exchange" are transaction-count heuristics, not verified identities.

Check those separately before you buy. Every report ends with a "Couldn't check" list.

### Chains

| Chain | Works with no key | With a free key |
|---|---|---|
| Base | ✅ new launches, seconds to about 2 minutes | ✅ older coins too (PublicNode token) |
| BNB Chain | ⚠️ launch, holder and liquidity checks; tracing who funded the first buyers often runs out of time | ✅ PublicNode token |
| Robinhood Chain | ⚠️ same as BNB Chain; 1 to 3 minutes | — |
| Ethereum | ❌ the report says the launch checks didn't run | ✅ PublicNode token |
| HyperEVM | not tested | ✅ PublicNode token |
| Solana | ❌ the public RPC rate-limits | ✅ Helius key (liquidity pulls; no pool-control check) |
| Elysium | ⚠️ slow; funder tracing runs out of time, and the serial-launcher check can add up to ~2 minutes | not tested yet |

A coin that is only minutes old may not be on DexScreener yet. The tool then asks you to pass `--chain`, and the
report says the liquidity checks had nothing to check. Run it again a few minutes later.

Free keys (2 minutes each):
- **PublicNode** personal token, free at [allnodes.com/publicnode](https://www.allnodes.com/publicnode). Covers Ethereum,
  Base, BNB and HyperEVM: `export PUBLICNODE_TOKEN=...`
- **Helius**, free at [helius.dev](https://www.helius.dev). Covers Solana: `export HELIUS_API_KEY=...`

Keys are read from environment variables only. Don't paste a key into a chat with an AI agent; set it in your shell.

## cluster-map

Paste a token address and get the answer as plain text in your chat:

- **One plain answer first**, for example "11 wallets that are probably one person or team hold 98.9% of the supply."
- **Each cluster:** how many wallets, what they hold now and bought at launch, and one sentence on why they're linked
  (funded by the same wallet, funded or bought within seconds of each other, or sent coins straight to each other).
- **Where the money went after launch:** ETH or SOL followed for up to 3 hops, for example "17.74 ETH went back to
  0x9bf4ef3459e2d376518ebb36bb992c0b38fc2c11, the wallet that funded them."
- **Linked wallets in full**, up to 20 per cluster in the chat (all of them with `--out`), and a "How this was read"
  list of exactly what was and wasn't read.

It takes from about a minute to half an hour, depending on the chain and how many holders have long histories. Each
chain needs one free key (Base: PublicNode, Robinhood Chain: Blockscout, Solana: Helius); see [SETUP.md](SETUP.md).
A cluster means wallets are linked by these transactions. It can't prove one person controls them, and links routed
through an exchange are invisible. Details and limits: [cluster-map/SKILL.md](cluster-map/SKILL.md).

## Install

You need Python 3.9 or newer (`python3 --version`; on a Mac, the one installed with Apple's Command Line Tools works).
There's nothing else to install.

```
git clone https://github.com/Gkisokay/crypto-skills
cd crypto-skills
```

**Claude Code:** copy the skills into your skills folder, then just ask Claude to check a coin.

```
mkdir -p ~/.claude/skills && cp -R launch-check cluster-map ~/.claude/skills/
```

> check this coin <paste the full token address>

**Codex, Cursor or any other agent:** open the `crypto-skills` folder and tell it:
"read launch-check/SKILL.md and check this coin: `<address>`".

**No AI, just the terminal:**

```
python3 launch-check/launch_check.py <address>
python3 launch-check/launch_check.py <address> --chain base
python3 launch-check/launch_check.py <address> --quick       # older EVM coin with a known age: skip slow history checks
python3 launch-check/launch_check.py <address> --timings     # print stage timing and RPC-call counts
python3 launch-check/launch_check.py <address> --deep        # serial-launcher: up to 120 s instead of 45 s
python3 launch-check/launch_check.py <address> --no-serial   # skip serial-launcher and report the omission
python3 -m unittest discover -s tests -q
```

A check takes from seconds to about two minutes on Base and one to three minutes on Robinhood Chain; Elysium's
serial-launcher step uses the same 45-second default limit (120 seconds with `--deep`). On an
older EVM coin, the launch, creator, funder and holder checks run automatically and take minutes; the liquidity
checks stay skipped. Use `--quick` to skip the slow launch-history checks when DexScreener provides the coin's age.
On Solana, `--quick` has no effect.

Always paste the full address. Copycat tokens share names and tickers.

## What leaves your machine

The skills have no server, no account and no analytics. Nothing is sent to the author. launch-check caches its
serial-launcher index in `~/.cache/launch-check/` (or the directory set by `LAUNCH_CHECK_CACHE`), and otherwise writes only Python's
`__pycache__` folder. cluster-map caches the answers it gets in `~/.cache/cluster-map/` (it can grow to hundreds of MB
and is safe to delete) and writes nothing else unless you pass `--out`. Both read keys only from environment variables.

It does make web requests, and each service below sees your IP address, like any website you visit:

| Service | What it is sent |
|---|---|
| DexScreener (`api.dexscreener.com`) | the token address |
| GeckoTerminal (`api.geckoterminal.com`) | the token address and its chain |
| Agora (`agoradex.app`, Elysium serial-launcher check) | public launch token addresses from Agora's own index |
| The chain's RPC endpoint: PublicNode (Ethereum, Base, BNB, HyperEVM), `rpc.mainnet.chain.robinhood.com`, `rpc.elysium.kinetiq.xyz`, `api.mainnet-beta.solana.com`, or Helius / whatever you set in `RPC_<CHAIN>` | the token address, its pool addresses, and the addresses of the creator, the first buyers, their funders and the top holders; your `PUBLICNODE_TOKEN` or `HELIUS_API_KEY` if you set one (to that provider only) |

cluster-map sends the token address and the holder wallets it looks up to the chain's provider: PublicNode (Base),
Blockscout (`api.blockscout.com`) and `rpc.mainnet.chain.robinhood.com` (Robinhood Chain) or Helius (Solana), with
your key for that provider.

Your own wallet address is not sent unless it is one of the wallets above. These services can see that your IP
looked up a coin. If you run launch-check through an AI agent, the address and the report also go to that AI provider
as part of your chat.

## Disclaimer

These skills are free research tools from an individual, shared as-is under the MIT license. Please read this before you use it.

- **Not advice.** Nothing here, and nothing the tool or an AI agent using it prints, is financial, investment, legal or
  tax advice, or a recommendation to buy, sell or hold anything.
- **It can be wrong or incomplete.** It reads public data through third-party services and applies simple rules. It
  can miss things, mislabel wallets and flag ordinary activity. "No red flags found" does not mean a coin is safe; it
  means these checks found nothing. Every report ends with a list of what it couldn't check.
- **Flags describe on-chain activity, not people or intent.** A flag says what an address did on a public blockchain.
  It does not say who controls that address or why they did it. "Creator" means the address that sent the token's
  first mint transaction, which can be a launchpad. Verify a flag yourself before you repeat it about anyone in
  public; what you post is your responsibility.
- **Use it at your own risk.** You alone are responsible for your decisions and any losses. To the extent the law
  allows, the author is not liable for anything arising from the use of this software or its output. See
  [LICENSE](LICENSE).
- **Your AI agent is your responsibility.** If you run this through Claude, Cursor, Codex or any other agent, you are
  responsible for what that agent does in your sessions: the commands it runs, the keys it uses, the trades it makes
  and anything it posts or sends. This skill only reads public data. It never asks for a private key or seed phrase
  and never signs or sends a transaction; don't give an agent wallet keys in order to use it.
- **Third-party services have their own rules.** The tools call DexScreener, GeckoTerminal, Blockscout and public RPC
  endpoints (PublicNode, Robinhood Chain, Kinetiq, Solana, and Helius or any endpoint you configure). Each has its own terms,
  rate limits and privacy policy, which apply to you when you run it. They can change or stop working at any time.
- **No affiliation.** This project is independent. It is not affiliated with, endorsed by or sponsored by any
  blockchain, exchange, DEX, launchpad, wallet, data provider or AI company named here. All names and trademarks
  belong to their owners.

## License

MIT; see [LICENSE](LICENSE). Use it, change it, share it.
