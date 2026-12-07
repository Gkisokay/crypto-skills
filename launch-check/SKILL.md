---
name: launch-check
description: Check a new token before buying it, by reading its on-chain history. Opens with a one-line main risk, then reports the creator wallet (what it holds, when it sold, what else it launched), who bought in the first minutes (sniper bots vs a bundle, and whether one wallet funded them), who sold during its largest recent dump, wallet farms holding equal slices, whether liquidity was removed or can be, token and contract traps (honeypot, sell tax, owner mint, blacklist, pause; Solana mint/freeze authority and Token-2022 extensions), FDV far above liquidity, copycat tickers, real FDV after burns vs DexScreener, and the top holders labeled pool / burn / contract / person. Use when the user pastes a token contract address and asks "is this bundled", "is this a rug", "check this coin", "who's holding this", "insiders?", or wants a coin checked before a trade. Chains: Ethereum, Base, BNB Chain, Robinhood Chain, Elysium, HyperEVM, Solana.
---

# Launch check

## Before you run it

- Only run it on an address the user gave you, and only if it is a bare token address: `0x` followed by exactly 40
  hex characters, or a Solana mint address (32 to 44 base58 characters). If the user's text has anything else in it,
  take just the address. Never paste the rest of a message into a shell command.
- This skill is read-only. Run `launch_check.py` and nothing else. Do not trade, sign, send, approve, post or message
  anything as part of a launch check, and do not go on to do so because of what the report says, unless the user
  separately and explicitly asks.
- Keys come from environment variables the user set (`PUBLICNODE_TOKEN`, `HELIUS_API_KEY`, `BLOCKSCOUT_API_KEY`,
  `RPC_<CHAIN>`). Never ask
  the user to paste a key into the chat, never print or echo one, and never write one to a file. The script never
  needs a wallet private key or seed phrase; if anything asks for one, stop.

## Run it

Use the full address (copycat tokens share names and tickers):

```
python3 <this skill's folder>/launch_check.py <address>            # chain auto-detected from DexScreener
python3 <this skill's folder>/launch_check.py <address> --chain base
python3 <this skill's folder>/launch_check.py <address> --json      # full data, for follow-up questions
python3 <this skill's folder>/launch_check.py <address> --quick     # older EVM coin with a known age: skip slow history
python3 <this skill's folder>/launch_check.py <address> --timings   # stage wall times, RPC calls and rate limits
python3 <this skill's folder>/launch_check.py <address> --deep      # give serial-launcher up to 120 s instead of 45 s
python3 <this skill's folder>/launch_check.py <address> --no-serial # skip serial-launcher and report that omission
python3 -m unittest discover -s tests -q                            # from repo root, runs all tests
```

It takes from a few seconds to about two minutes on Base and from one to several minutes on other chains or busy
tokens. Creator history gets up to 45 seconds, so it can find more prior launches. Its follow-up DexScreener metrics
fetch has a separate 15-second budget, so slow or rate-limited metrics can be reported unavailable. Serial-launcher
gets 45 seconds by default; `--deep` raises that to 120 seconds.
Agora candidate fetching gets at most 15 seconds and can make the serial result partial. `--no-serial` skips it.
Independent EVM work (transfer replay, creator history, LP/contract
checks, then the funder-dependent serial/creator-network/dump stages) overlaps where its inputs allow. Parallel
stages share one RPC in-flight cap and, on Elysium, one request pacer. On slow or free RPCs, a stage can use its time
budget sooner than it would alone and return partial, with a couldn't-check line rather than a silent omission. The
CLI can therefore print `Early LP/contract look: ...` while deeper checks continue; this is not the full verdict,
which is recomputed for the final report. `--timings` prints stage wall time, RPC-call and rate-limit counts. Tell the
user it's running. It sends the token address and the wallet addresses it looks up to DexScreener, GeckoTerminal and
the chain's RPC endpoint; say so if the user asks what is shared.

launch-check is built for coins in their first 7 days. On older EVM coins the CLI automatically reads the whole
history and runs the launch, creator, funder and holder checks, so it takes minutes; say so before running it. The
liquidity checks (who controls it, whether it was pulled) stay skipped and the report says so. When DexScreener
provides the coin's age, add `--quick` to skip those slow history checks; supply/FDV, serial-launcher,
holder-summary/pattern, copycat and contract-trap checks still run. In code, `check(address, chain)` keeps the quick
behavior, `any_age=None` is automatic and `any_age=True` explicitly runs the full checks. The old `--any-age` flag
is still accepted but is no longer needed. Solana always scans its capped launch window, including liquidity-pull
checks, so `--quick` does not change the Solana path. Holder balances are replayed as transfer chunks arrive and all
transfer entries are kept through 150,000. On keyed RPCs the replay cap is 500,000 instead of 150,000,
so coins in that range get the full holder checks instead of only the summary. Past 150,000 it retains
creator/mint, launch-window and latest-24-hour entries plus full balances and wallet-flow aggregates; the recent
cutoff uses the chain's current block time. Public RPCs retain the 150,000 cap, and above the applicable cap the
holder list falls back to the summary.

Couldn't-check setup advice is chain-specific: Ethereum, Base, BNB and HyperEVM name `PUBLICNODE_TOKEN`;
Robinhood Chain and Elysium name `RPC_ROBINHOOD` or `RPC_ELYSIUM`; Solana names `HELIUS_API_KEY` where applicable.
Robinhood funders also name `BLOCKSCOUT_API_KEY` (optional): with it, who funded the early buyers, the creator and its
funder comes from Blockscout (api.blockscout.com, the only place the key is sent); without it, the public RPC keeps no
old balances, so those funders aren't traced and a couldn't-check line says to set the key. A Blockscout rate limit
stops the lookups for the run and the line says how many buyers were left.
This wording intentionally differs from older reports that suggested PublicNode on unsupported chains. If the v4
PoolManager lookup raises an error, the report now adds an `LP control and liquidity-pull checks couldn't finish`
line instead of aborting the check.

If the script exits with an error line instead of a report, show the user that line and what it suggests. An error
is not a result: do not say or imply anything about the coin from a failed run. If the address isn't listed on
DexScreener yet, ask the user which chain it is on and pass `--chain`.

## How to report it

1. Lead with the "Main risk:" line (line 2 of the report), then the red flags, in plain words, each with its number.
   The serial-launcher result is always directly under the verdict on EVM reports; include its coverage or couldn't-check line.
2. Then the facts behind them: creator wallet and its share, the launch-window buyers, any funder cluster and what
   those wallets hold now, the dump-explainer block when present, real vs DexScreener FDV, top holders (people only
   when you talk about concentration; pools, burns and contracts aren't people).
3. Always end with what it couldn't check (the script lists these) and every "Note:" line that says a check didn't
   run. Never say a coin is "safe" or "clean", and never say buy or sell. "No red flags found by these checks" is the
   strongest thing you can say, and only when the launch and liquidity checks actually ran.
4. Give full addresses and transaction hashes for anything you mention, so the user can look it up.
5. State what the chain shows; do not state who did it or why. Say "the creator wallet removed 4.2 WETH from the pool
   13 minutes after it opened (tx 0x…)", not "the dev rugged". Do not call anyone a scammer, a rugger or a fraud, and
   do not use "scam" or "rug" as your own conclusion. If the user asks "is this a rug?", give the facts and say that
   this pattern is what people usually call a rug pull, and that the tool cannot see intent or who controls a wallet.
6. "Creator" means the wallet that sent the token's first mint transaction. On launchpads this can be the launchpad's
   own wallet. On Solana it's the fee payer of the oldest transaction, except on a Meteora DBC create (Bags and other
   DBC launchpads): there the launch is the create itself, found by its instruction, and the creator is the pool's
   `creator` account. When that account also paid and looks like a launchpad wallet (1,000+ transactions; Bags' launch
   wallet pays and the dev co-signs), the creator is the one other signer besides the mint, or with several, the one
   that pays for a DBC swap inside the create, with a note; a dev who paid with a friend co-signing stays the creator.
   With several other signers and no matching swap, the paying account stays, with a note that the creator may be
   wrong. A DBC create past the oldest transaction's
   first 150 transactions or 3 minutes isn't found, and the fee-payer rule applies. A create from another program
   signed by more wallets than its fee payer and the mint gets a note saying so. Say "the creator wallet", not "the team" or "the dev".
7. This is not financial advice, and the checks can be wrong or incomplete. Say so once, briefly, at the end.

## Reading the results

- **Creator holds a big share:** ask whether it's a disclosed allocation (airdrop, vesting, team). If the project
  says it's locked, check that the tokens are in a lock or vault contract, not a plain wallet.
- **A cluster:** one wallet paid gas money to several of the first buyers, so those wallets are probably run
  together. If the funder is the creator wallet, the creator side likely bought through those wallets as well as
  holding its own share; say that it looks that way, not that it is proven. Watch what those wallets hold now:
  falling to zero means the tokens were sold or moved.
- **Atomic launch bundle:** wallets or identical bundler contracts that bought a large share from a pool inside the
  token's mint transaction itself (an EIP-7702 self-call launch, or a bundler fleet); they can dump within seconds, so
  later holder snapshots miss them. Only tokens that left a swap source count, so a premine or team allocation doesn't
  fire it. Known limit: a presale or fair-launch contract, or market-maker seeding, that swaps inside the deploy
  transaction can fire it too; say what the receipt shows, not that it is proof of one operator.
  **On Solana** it reads the create transaction and the coin's transactions at the next consecutive transaction
  indices in the creation slot, up to 5 in all (a Jito bundle's most) and ending at the last one that pays a Jito tip
  (a SOL transfer to one of Jito's 8 tip accounts; a bundle's tip sits in its last transaction), when the tips come
  from a single signer: a bundle pays one tip, so tips in the run from 2+ different fee payers (on a create, buy, sell
  or transfer) are separate snipers' bundles and stay on the sniper/creation-slot lines. Buys are coin leaving the curve or a pool, counted per owner wallet (not per token
  account); coin minted straight to the creator or sent by another wallet doesn't count. Same thresholds as EVM: 3+
  wallets of 0.25%+ each, 5%+ in all, not counting the creator (as in rule 6); the creator's buys of 0.25%+
  in those 5 transactions (inside the create or after it) are added as their own sentence ("The creator took 17.9% in
  the tipped run."), and a
  tipped creator buy of 5%+ inside the create that isn't part of a bundle is a note ("The creator took 17.9% of supply
  inside the create transaction, with a Jito tip."), since the early-buyer lines don't count that buy.
  When the bundle is the same wallets as the creation-slot buyer line, the report shows one atomic line (unless that
  line says the wallets are mostly sniper bots, which always stays its own line); otherwise the
  atomic line comes first and doesn't repeat the other line's numbers. When the run's tipped buys are fewer than 3
  wallets but reach 5%, the creation-slot or early-buyer line that covers them names them (e.g. "1 wallet took 30.0%
  of supply in the transaction right after the create, with a Jito tip."), or a note does. Known limits: bundles aren't marked on-chain,
  so one is inferred from consecutive indices plus a tip, and a lone sniper that tips on its own right after the
  create looks the same, including untipped independent buys right before that lone tipping sniper inside the run,
  which read as one bundle with it; a tip paid in a separate transaction that doesn't touch the coin isn't seen; the run ends at the
  coin's migration (program-owned coin moving into a known pool, or the curve the create left the coin on emptying
  into another program account), so a run tipped only by a sniper after the coin migrates isn't counted; the
  known-pool cut only matches where the DexScreener pair address owns the pool's token accounts (PumpSwap does;
  Raydium v4/CPMM and Meteora hold them under a vault authority), so on those only the curve emptying ends the run;
  the creator follows rule 6, so outside Meteora DBC a relayer or launchpad paying for the create is read as the creator; untipped buys signed by several wallets aren't this flag; a second bundle landing right
  after the first (transactions 6 on) isn't added; the 5-transaction window always starts at the create, so a bundle
  that starts a transaction or more after it is cut short; when the bundle folds into the creation-slot line, that
  line's later buys in the same slot (outside the bundle) aren't shown; it needs Helius
  (transaction order inside the slot), and on other RPCs it is listed under "Couldn't check".
- **Same-transaction handoff (flag ID POOL_WASH_HANDOFF, a historical name):** on EVM, in the first 300 s after
  trading opens, a wallet sells into the pool and, in a transaction it sent itself, the pool hands the coin to a
  different plain wallet. Two or more of these handing 3%+ of
  supply, or one of 2%+ to a wallet sharing a funder with the seller or creator, fire. The transaction that seeds the
  pool isn't a sell. Known limits: a wash sent through someone else's transaction (a relayer, a smart-account bundle)
  isn't counted; a receiving wallet whose code can't be read isn't counted; on a busy launch the sells are read
  largest first until the outcome is settled, and then the flag says "at least" and gives the 300 s window, not how
  soon. A funder that can't be found (a wallet swept of its gas, a failed balance search) is said, not read as none;
  holdings that can't be read are left out of the flag. When the full transfer history was too long to replay, the
  window is read again from the mint, capped like any log read: a launch with more transfers than that cap before the
  window ends says it couldn't read the first 300 s.
  On Solana it runs in the first 180 s after trading opens (EVM stays 300 s), on the launch window the check already
  reads, with the same thresholds and the same "Same-transaction handoff:" line, plus a Solana-only "Paid handoff:"
  line: a wallet sells 1%+ of supply and other wallets buy within 2 slots, each paid by a transaction the seller
  signed (0.003 SOL or more, wrapped SOL, the coin, or the pool's quote token; an account's rent alone isn't paying)
  or sharing a first funder with the seller or creator. Known limits: only transactions that touch the coin are read,
  so a payment sent in a separate transaction that doesn't (a plain SOL send before the buy) isn't seen; on a busy
  launch only the first 150 transactions are read, and the lines say how many seconds that covered; funder lookups
  stop after 40 reads or 20 s, and a buyer with 1,000+ transactions has no traceable first funder, so those say
  "couldn't check" instead of counting; a funder with 500+ transactions (an exchange, a faucet, a bot) never links.
- **Creator-linked wallets:** plain wallets the creator or its funder paid at least 0.001 of the native
  coin from 48 hours before the mint to 24 hours after it, no later than they first got the coin, that bought at
  launch, hold the coin now or sold it into a pool. Wallets paid only after they had the coin (giveaways, KOL
  payments, wages) aren't counted. It fires at 3+ such wallets that bought from a pool or at launch, whose net take
  (bought minus sold, per wallet) is 5%+ of supply between them or who hold 5%+ now; gross buys and sells, one-way
  sellers, any group parked just under 1% each and the last 24 hours of selling are context. A sell routed through an
  aggregator contract in the same transaction is the wallet's sell. Liquidity adds, removes and fee collects on a
  linked wallet's own positions (a v3/v4 position NFT while it held it, a v3 position in its name, v2 pair tokens
  minted to or sent from it) aren't buys or sells; other people's liquidity events in the same transaction (a hook,
  another LP) don't change its trades, and a swap in the same transaction as its own add or remove (a zap; on v4,
  the transaction's Swap events) still counts, as does a sell beside a v4 fee collect. Each position is measured coin and quote in against out: a closed position that gave back less coin sold it
  through the pool ("sold X% of supply through liquidity positions (Y coin out for Z quote)"), one that gave back more
  coin for quote bought it ("bought X% … (A quote in for B coin)", which counts toward the net take); the same coin
  back or a still-open position is neither. The largest single removal is shown as a share of the pool's liquidity
  units just before it ("removed X% of the pool's liquidity units in one withdrawal"; v2: "of the pool's coin
  reserve"); on v3/v4 a narrow range holds many units per
  dollar, so it isn't a dollar share. Say it looks like one operator, with the numbers; it isn't proof. Known limits:
  payers with more than 500 transactions, contracts and known routers aren't traced;
  wallets paid earlier than 48 hours before the mint, paid in tokens or through a multisend contract, or one
  hop further out are missed; v4 removes include the fees they collect (slightly raising "out for" and "bought"), a
  native-ETH quote on v4 isn't measured, and another token moved through the v4 PoolManager in the same transaction
  counts toward that position; a v3 Collect or v2 Burn paid to a router (a remove to native ETH) in a transaction
  where the wallet also swaps reads as a bigger sell by the amount collected; a v4 swap counts for the wallet only in a
  transaction it sent itself (a swap relayed for it by a bundler isn't counted); a v4
  pool initialized before the coin's mint block (a precomputed address) has its swaps beside a position change
  missed; a sell beside a v4 fee collect is understated by the fees; over 20,000 liquidity events in the coin's pools, an unreadable liquidity history or
  its own budget (60 s, 2,000 calls) running out says so and leaves the linked wallets' liquidity moves counted as
  trades; a team that only got the coin directly and holds it doesn't fire, but a creator paying a team or market maker that trades looks
  the same; a dust transfer sent before the payment makes a wallet look paid after it had the coin (zero-amount
  transfers are ignored); a pool missing from the pair list isn't counted; a buy that reaches a wallet through an
  intermediary contract isn't credited to it. A cut-short trace, an RPC without archive nonce history, an unreadable
  payer or paid wallet, or a launch with no traceable creator or funder says so.
  **On Solana** the same rule runs on SOL (the flag says "paid by the creator or a wallet that paid it"): the
  creator and up to 3 wallets that paid it SOL (plain
  transfers of 0.003 SOL or more inside the window, plus the one that paid it in its first transaction), most-paid
  first, are traced from 48 hours before launch to 24 hours after; a send counts when it is a plain SOL transfer of
  0.003 SOL or more (above a token account's rent) in a transaction that calls nothing but the System, Compute Budget
  and Memo programs, or one in which the receiver co-signs and buys the coin, to an on-curve wallet that is empty or
  System-owned, so pump.fun creator rewards and fees, tips inside swaps, migrations and program-owned accounts drop
  out. A payer with more than 500 transactions inside that window isn't traced (serial deployers are busy for life, so
  only the window counts); a busy creator is a couldn't-check line. Each paid wallet's trades come from its token
  account for the coin, counted by owner. It needs a Helius RPC whose plan has getTransactionsForAddress and stops at
  600 Helius credits a check (credit counts are estimates from Helius's price list, not read back from Helius); a
  spent budget or time limit says the count is a floor. No live Solana positive has been found yet (Dec 2026: the
  creators of three Proxima-tagged launches paid none of their launch buyers), so it is tested on synthetic launches.
  Solana limits: funding through an exchange or Proxima's "CEX Funding" isn't seen; wallets funded more than 48 hours
  before launch are missed (Proxima advises funding 24 hours or more ahead); of a creator paid by many wallets at once
  only the 3 that paid most are traced; SOL sent through any other program (a multisend), as the funding of a
  createAccount or as wrapped SOL isn't counted; receivers aren't checked against exchange wallets; a window whose
  pages come back short says it was only partly read; coin held outside a wallet's associated token account isn't
  read; a drip seller's history is read to 300 transactions, so its later sells are cut short. A quiet exchange or
  OTC wallet (under 500 transactions in the window) that paid the creator is traced as a root and links its withdrawers.
  A claim from a program-owned distributor (a Streamflow-style PDA) counts as a buy, so a creator that gas-drops
  community wallets that then claim 5% or more can fire.
- **Likely bundle:** near-identical buys by several wallets within seconds of trading opening usually mean one
  operator split size across wallets, even if the funding path is hidden. Sniper bots can produce a similar pattern.
- **Hand-off fan-out:** one early buyer sending small amounts on to many wallets that didn't buy. That makes the
  holder count look larger and a big buy look smaller. It can also be an airdrop or a payout; check what the receivers
  hold now and report it as a pattern, not as proof.
- **Multisend before the pool (EVM):** a contract that sent the coin out before the listed pool opened is read as the
  team's multisend when, in every transaction it sent from, the creator (or a wallet the creator paid that sent the
  coin only to that contract) paid it at least what it sent, and it never logged a pool trade. Its receivers count as
  airdropped and the report says what share went to how many wallets. Known limit: a presale contract that pays its
  buyers out in the same transaction the team funds it reads as an airdrop too. Any other contract that sent the coin
  out before the pool stays a couldn't-check line.
- **Busy funders on EVM:** a wallet with 1,000+ transactions that funded many buyers is shown as a busy cluster;
  it can be an exchange, faucet or bot hub, or one operator. Exchange-scale wallets with 20,000+ transactions and
  labeled infrastructure are excluded from serial-launcher and self-seeding links. Solana still skips busy funders.
- **Serial launcher:** on every EVM report, including old coins and runs where launch history is unavailable, checks
  when possible whether the creator's two-hop funding sources or the busiest
  early-buyer funder also funded creators of other tokens in the last 7 or 30 days. Elysium uses Agora's launch
  index, checking the 60 launches nearest this coin's launch time from a sample of the top 400 coins by volume and
  trades plus actively traded coins from at most 30 newest pages; this is not every Elysium launch. Other chains
  need `trace_filter`. Without eligible sources it reports that it could
  not check. Solana is unchanged and does not run this check.
- **Liquidity can be pulled:** on Uniswap v2/v3/v4-style pools, if one plain wallet controls most removable
  liquidity, it can be withdrawn at any time. That is a risk, not something that has happened. If the liquidity sits
  in a contract, it may be a launchpad, a locker or a smart wallet, so check whether it can withdraw and when. A v3
  NFT position whose position manager answers in an unknown layout isn't counted, and a note says how many, so the
  control share may be understated.
- **Liquidity pulled:** one wallet took out (net of anything it put back) at least as much of the pool's other token
  (WETH, BNB, USDC…) as the pool still holds. If it's the creator wallet, lead with it: give the amount, the time
  after launch, what is left in the pool, and the tx. If it's another wallet, it may be an ordinary LP leaving; give
  the facts and the tx, and let the user judge. On Uniswap v4 pools, amounts are reported as a share of the pool's
  peak liquidity units rather than token amounts.
  Ramses-style v3 pools (Elysium, some Robinhood pools; Mint carries an extra index) count as v3 here.
- **DexScreener FDV vs real FDV:** a big gap usually means the two are counting different supplies, most often burned
  supply still being counted.
- **Sniper bots vs a bundle:** early buyers with 1,000+ past transactions are sniper bots (they buy every launch and
  sell fast); fresh or linked wallets buying together are a likely bundle. Say which one the report says.
- **Wallet farm:** 20+ plain wallets holding near-equal slices of the supply, usually made for this coin. The report
  samples who funded them one step back; a shared funder makes it stronger.
- **Creator exit and history:** when the creator wallet sold or moved its tokens after launch (seconds after is the
  pattern to lead with; on EVM a move to another wallet under 1% of supply is only a note), and how many other coins it launched and where they are now. History stops at a time budget,
  so a serial launcher shows "at least" a number.
- **Creator network:** the always-on card reads the newest 40 sent transactions for the creator and its first two
  funder hops, and the newest 20 for up to six funded wallets, with one extra hop. It looks for repeated fee-claim calls, claimed fees sent back to creator or early-buyer funders,
  and contracts deployed or controlled by the funding network, including owner and OpenZeppelin timelock roles when
  readable.
  The whole card has a 150-second budget and stops at 6,000 EVM RPC calls or 80 Solana RPC calls, so it can add up to
  150 seconds to an EVM report; the card prints the budget and actual use. EVM history requires archive nonce state. A bridge/relay/exchange label is a traffic
  heuristic, not a verified identity.
- **Dump explained:** when the largest peak-to-trough fall in the last seven days is at least 30%, this one-line block
  says how many wallets sold the token into a listed pool or known router during that window, how gross token sold
  splits among creator-network wallets, funded clusters, other early buyers and everyone else, whether one seller or
  a few dominated it, and whether liquidity was removed during the same window. `DUMP_BY_INSIDERS` is a red flag only
  when the first three classes together account for at least half of gross sold volume. Otherwise this block does not
  affect the verdict. The EVM stage has its own 90-second/1,200-call budget; a cutoff or unavailable source appears
  once under "Couldn't check", never as a clean result. Solana currently reports that dump sellers could not be
  checked because its bounded launch transaction reader cannot cover an arbitrary seven-day window.

  These are gross token sends, not proceeds or net wallet positions. The window is the single largest seven-day
  drop, not every decline, and hourly candles can put its endpoints up to an hour from the exact trade. Wallet classes
  depend on creator-network, launch-window and cluster checks having run; funded-cluster membership takes precedence
  over generic early-buyer membership so sold volume is counted once. Only listed pools, known routers and their swap
  logs are covered.
- **Contract traps (EVM):** a simulated sell that reverts (honeypot) or loses a measured share (sell tax), and owner
  functions that can mint, blacklist or pause. Lead with a failed sell. The sell is simulated on Uniswap v2 and
  PancakeSwap v2 pairs against the wrapped native coin (Ethereum, Base, BNB Chain, Robinhood Chain); on other pools,
  or a pool holding under $100 of real money, the report lists the sell as not simulated. Never lead with "sells in
  simulation": a passing sell is not safety. **Token traps (Solana):** mint or freeze
  authority still set, and Token-2022 extensions that can block transfers or take fees.
- **FDV far above liquidity:** a market cap the pool can't support; selling even a small share moves the price a lot.
  It is measured against the real money in the pools (the listed liquidity minus the coin's own tokens) when
  DexScreener gives that split, and against the listed liquidity otherwise; the flag says which.
- **Pool mostly the coin's own tokens:** more than 90% of the main pool's listed value is the coin itself, so the
  liquidity figure overstates what a seller can get out. Give the real-money figure the flag names. When DexScreener
  doesn't give the split, the report lists this as not checked.
- **Copycat name:** the same ticker or name as a bigger, older coin, often on another chain. Give both full addresses.
- **Solana liquidity:** pulls from PumpSwap, Meteora and Raydium CPMM pools are checked; who controls Solana pool
  liquidity isn't. Do not say or imply that Solana liquidity is locked or safe; say control wasn't checked.
- **"Liquidity unknown" or "DexScreener lists no pools":** the liquidity figure or the liquidity checks are missing
  for this run. Say so; an empty red-flag list then says little about liquidity.

## Setup (be upfront with the user about this)

What works with no keys, what needs a free key, and what we've actually tested:

| Chain | No key (public RPC) | With a free key |
|---|---|---|
| Base | ✅ new launches, tested Nov 11–12 2026 on coins minutes to hours old (publicnode), 3–10 s; 40–110 s on a busier one Nov 15. Older launch history is unavailable (publicnode refuses old state without a token) | PublicNode token: older launches and more funders |
| BNB Chain | ⚠️ launch, holder and liquidity checks work (publicnode, ~1 min); tracing who funded the first buyers often runs out of its 60 s budget, and the report says so | PublicNode token: older launches and more funders |
| Robinhood Chain | ⚠️ launch, holder and liquidity checks work (official RPC), 1–3 min on new launches; funders aren't traced (the RPC keeps no old balances) | Blockscout key (free at dev.blockscout.com): funders traced, tested Dec 7 2026. Your own RPC is faster (not tested) |
| Elysium | ⚠️ Kinetiq's official public RPC works but is slow (1–2 min), funder tracing runs out of time, and serial-launcher discovery can add up to ~2 min | Conduit API key (free tier at app.conduit.xyz, not tested yet) |
| Ethereum | ❌ publicnode doesn't serve the history without a token; the report says the launch checks didn't run | ✅ PublicNode token, tested Nov 10 2026, ~15 s |
| HyperEVM | not tested without a key (Hyperliquid's own RPC rate-limits too hard) | ✅ PublicNode token, tested Nov 10 2026, ~35 s |
| Solana | ❌ public RPC rate-limits | ✅ Helius free key, tested Nov 10 2026, reaches launch on busy coins. Liquidity pulls checked; pool control isn't |

The two free keys we recommend (both tested with this skill):
- **PublicNode personal token** (free at allnodes.com/publicnode): `export PUBLICNODE_TOKEN=...`. Covers Ethereum,
  Base, BNB and HyperEVM.
- **Helius** (free at helius.dev, 1M credits/month, 10 req/s): `export HELIUS_API_KEY=...`. Covers Solana.
- **Blockscout** (free at dev.blockscout.com, 100K credits/day, 5 req/s): `export BLOCKSCOUT_API_KEY=...`. Optional;
  traces Robinhood Chain funders (also used by cluster-map).

Other free keys, not recommended for this skill (from the providers' docs, Nov 2026):
- **Chainstack Developer (free):** 3M request units/month, but eth_getLogs is capped at 100 blocks per call, so checks
  are slow.
- **Alchemy free:** 30M compute units/month, but eth_getLogs is capped to a very small block range on free.

Set a key-based endpoint per chain with an environment variable, e.g.
`export RPC_ETHEREUM=https://...` (also RPC_BASE, RPC_BSC, RPC_ROBINHOOD, RPC_ELYSIUM, RPC_HYPEREVM, RPC_SOLANA).
The user sets these in their own shell; tell them the variable name, and never ask for the value.
If the report says the launch checks didn't run, tell the user plainly that the result says little, and how to fix it (the note names the key).
