---
eip: XXXX
title: Standardized Vault Permit Hook
description: Minimal hook interface for gasless vault approvals
author: Dhanush Naik (@dhanushlnaik)
type: Standards Track
category: ERC
status: Draft
created: 2026-12-23
---

## Abstract

This proposal defines a minimal hook interface allowing tokenized vaults to accept permit-based approvals in a single transaction.

## Motivation

Standardizing permit hooks avoids custom wrapper contracts and reduces integration friction across wallets and DeFi protocols.

## Specification

When a caller invokes `depositWithPermit` on a compliant vault contract, the contract MUST verify the EIP-712 signature deadline, execute the permit call against the underlying asset, validate the resulting allowance, and mint the corresponding shares to the receiver before emitting the standard Deposit event.

## Rationale

Reusing a single hook entrypoint minimizes bytecode overhead and preserves backwards compatibility with existing ERC-4626 vaults.

## Security Considerations

Signature replay is prevented by binding the permit payload to the chain ID, verifying contract address, and incrementing the signer nonce.

## Copyright

Copyright and related rights waived via [CC0](../LICENSE.md).
