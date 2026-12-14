# Getting Started

Welcome to the YadaCoin developer documentation.

## Sections

* [`did:yadacoin` DID Method Specification](./did-yadacoin-method-spec) - W3C DID method specification for the YadaCoin blockchain.
* [KEL Agent Auth Protocol](./kel_agent_auth_spec) - Protocol for authenticating AI agents using the Key Event Log.
* [Post-Quantum Signatures (ML-DSA-65)](./post_quantum) - Hybrid ML-DSA + secp256k1 rollout, policy flags and roadmap.
* [PQ Merge Orchestrator](./post_quantum_merge_orchestrator) - Procedure for integrating the staged ML-DSA-65 PQ work into a feature branch.
* [Custom Tokens and Token Wrapping (plan)](./custom_tokens_plan) - Design rationale and open decisions for account-style tokens carried by KEL entries.
* [Custom Tokens (implementation design)](./token_design) - Implementation contract for the token ledger, consensus wiring and activation.
* [KEL Multi-Rotation Transactions (v8)](./kel_dual_rotation_v8) - Single-transaction KEL advance and the remaining implementation phases.
* [Quadruple Implementation Plan](./quadruple_implementation_plan) - Combined tokens + ML-DSA-65 + KEL v8 + verifier claims integration contract.
* [Integration Testing](./integration_testing) - Configurable scenario catalog, runner and kickoff/monitoring dashboard.
* [Quadruple Release Checklist](./release_checklist) - Release gates, audit scope, regnet soak and activation rehearsal.
* [`API`](./API) - Create a new project.
    * [`explorer`](./API/explorer) - Explorer endpoints will return relevant blockchain information for various search terms.
    * [`graph`](./API/graph) - Endpoints necessary for creating a YadaCoin enabled application.
    * [`node`](./API/node) - These endpoints are used by miners and nodes with a fully synchronized copy of the blockchain.
    * [`pool`](./API/pool) - Pool endpoints enable pool related functions for client and server.
    * [`wallet`](./API/wallet) - Wallet endpoints provide features for individual user wallets.

## Pull requests welcome!

If you see incorrect or missing information, typos, etc. please either fork this repo, correct the issue and submit a pull request or goto https://discord.gg/JEDJaFS and send a message to @yadacoin#8322. Thanks!
