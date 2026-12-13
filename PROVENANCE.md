# Provenance

This document records where the code in `qianji-cli` comes from.

## Derivation

`qianji-cli` is derived from [`BerBai/qianji-mcp`](https://github.com/BerBai/qianji-mcp)
v1.1.1 (MIT). The upstream package was renamed (`qianji_mcp` → `qianji_cli`,
distribution `qianji-cli`, version reset to 0.1.0) and then modified. The
upstream copyright line and MIT license text are retained in
[`LICENSE`](LICENSE) and [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).
Upstream's own clean-room statement (its implementation is based on black-box
observation, public documentation and appropriately licensed references) applies
to the inherited code; this project does not re-certify it beyond that.

## What was added or changed here, and its sources

New or changed parts (credential source chain and Mac App login-state decryption,
default device profile, dry-run/`--confirm` gate, asset-linked bills and balance
verification, editing asset-linked bills, audit log, duplicate check, incremental
bill cache) are original code written for this project. They are based only on:

1. black-box observation of requests and responses made with the author's own
   Qianji account (see the author's private research notes, dated 2026-12-13);
2. the author's earlier personal script (`qianji-api`, written by the author,
   not published), which had been verified end-to-end against the live service;
3. publicly available interoperability facts, such as the static AES key/IV used
   by the official macOS app to protect its stored login state (taken from a
   public profile and confirmed by observation; documented in
   `qianji_cli/credentials.py`);
4. the inherited MIT-licensed upstream code.
5. for bill image upload only: the MIT-licensed `ljq29/MCP_qianji` upload
   flow, adapted to the standard library (notice in `THIRD_PARTY_NOTICES.md`).
6. for multi-currency: the MIT-licensed conversion rules of
   `fangzhengjin/qianji-mcp` and refund model of `Nevery-qiao/qianji-agent`
   (notices in `THIRD_PARTY_NOTICES.md`), plus a read-only reconstruction of the
   `extra.curr` data model from the author's own ledger.

## What is not included

- No APK contents, decompiled Java/Kotlin/Dart, smali/JADX output, disassembly,
  or copied official client code.
- No source code from repositories without a license, including
  `SIPC/QianJi-CLI` and `cloverstd/qianji-bridge`. Where those projects
  implement similar features, the implementation here was written
  independently.
- No official binaries, images, fonts or other copyrighted assets.
- No user credentials, account identifiers, ledger data or test fixtures derived
  from a real account.

## Contributor checklist

Before submitting code or documentation, confirm that:

- no decompiled, official-client, or unlicensed third-party source was copied;
- new protocol facts are described as observations, not copied expressions;
- any third-party code or asset has a compatible license and a notice update;
- no real uid, token, device ID, ledger name, asset name or amount is committed;
- the change does not imply that the project is affiliated with or authorized by
  Qianji.
