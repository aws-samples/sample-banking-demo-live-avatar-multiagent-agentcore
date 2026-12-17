# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

Multi-agent research platform built on Amazon Bedrock AgentCore + Strands Agents SDK + React 19. AgentCore Runtimes (orchestrator + avatar + A2A fraud research), an MCP Gateway with Lambda tools, multi-agent research pipelines, Knowledge Base (S3 Vectors), AgentCore Memory/Identity/Policy/Evaluations/Harness, Bedrock Guardrails, and a Cloudscape + Tailwind frontend.

> **This is the `mvp` branch** — the customer-deployable build. Internal-only
> tooling (an internal deploy CLI, a source-stripping processor, diagram/doc
> generators) and the internal federated-auth Cognito constructs have been
> removed, and the LiveKit voice path is gone. Auth is standard Cognito with
> self sign-up. Deploy with plain CDK.

## Common Commands

```bash
npm install                      # Install all deps (also sets up Python venv via uv, installs ruff)
npm run cdk -- bootstrap              # One-time per account/region
npm run cdk -- deploy "*/**" -c stage=dev   # Deploy all stacks
npm run cdk -- synth -c stage=dev           # Synthesize + cdk-nag validation
npm run cdk -- destroy "*/**" -c stage=dev  # Destroy stacks
npm run build                    # TypeScript compilation (tsc)
npm run test                     # Jest tests (from test/ directory)
npm run lint                     # ESLint + ruff check
npm run format                   # Prettier + ruff format
npm run commit                   # Interactive conventional commit (commitizen)
npm run -w frontend dev          # Vite dev server on :3000
npm run -w frontend build        # Build frontend (tsc -b && vite build)
npm run cdk -- <command>         # Direct CDK CLI (pinned to 2.1121.0)
```

`bin/app.ts` falls back to `CDK_DEFAULT_ACCOUNT` / `CDK_DEFAULT_REGION` (default
`us-east-1`) when `cdk.json` leaves `accounts.{stage}.id` null, so a deploy works
against whatever credentials are active without editing config.

## Architecture

### CDK Stack Pattern

```
bin/app.ts → lib/stage.ts (ApplicationStage)
  ├── Frontend         — S3 + CloudFront (OAC) + WAF (CloudFront scope)
  ├── Auth             — Cognito User Pool/Client/Identity Pool + M2M OAuth2 + WAF (Regional)
  ├── Shared           — DynamoDB (3 tables) + S3 (4 buckets) + Knowledge Base (S3 Vectors) + Neptune (optional)
  ├── Backend          — AgentCore Gateway (MCP tools) + Runtimes + Memory + Identity + Policy + Evaluations + Harness + Guardrails + Feedback API
  ├── TavusAvatar      — [flag: tavus_avatar] ECS Fargate Pipecat worker + Cognito-authorized offer API
  └── FrontendDeployment — CodeBuild builds React app in-cloud, deploys to S3
```

**Deployment order**: Frontend + Auth deploy in parallel. Backend depends on Shared + Auth. FrontendDeployment must be last (consumes cross-stack env vars).

**Stack naming**: `{stage}/{projectId}-{StackId}` — the custom `Stack` base class (`lib/common/constructs/stack.ts`) auto-prefixes with `projectId` from `cdk.json`.

### 2 AgentCore Runtimes

| Runtime      | Protocol  | Model                                      | Purpose                                                                                        |
| ------------ | --------- | ------------------------------------------ | ---------------------------------------------------------------------------------------------- |
| Orchestrator | HTTP/SSE  | Claude Sonnet 4.6                          | 6 modes: research, research_execute, menu, chatbot, generic_research, generic_research_execute |
| Avatar       | WebSocket | Nova 2 Sonic + Nova 2 Lite (tool selector) | Real-time voice conversation with 5 selectable personas                                        |

### Multi-Agent Pipeline (In-Process)

All agents run in-process within the orchestrator runtime. No HTTP between agents.

**Research pipeline** (2-request pattern for human-in-the-loop):

1. Request 1 (`mode=research`): Planner Agent → emits plan JSON for user review/edit
2. Request 2 (`mode=research_execute`): Researcher → Synthesizer → PDF Writer → 12-section PDF report

**Menu pipeline** (`mode=menu`): Menu Designer → Menu PDF Writer (with Stability SD3.5 product images)

**Chatbot** (`mode=chatbot`): Single conversational agent with Bedrock Guardrails applied at model level.

### Gateway — MCP Lambda Tools

All Lambda tools: Python 3.13, ARM64, auto-bundled with `requirements.txt` during synth.

| Tool                    | Memory | Timeout | Purpose                                     |
| ----------------------- | ------ | ------- | ------------------------------------------- |
| `kb_search`             | 256 MB | 5 min   | Bedrock Knowledge Base hybrid search        |
| `kb_ingest`             |        |         | S3 event → copy to KB bucket → start ingest |
| `web_search`            | 256 MB | 5 min   | Nova Pro with web grounding                 |
| `pdf_generator`         | 512 MB | 15 min  | ReportLab PDF generation → S3 presigned URL |
| `image_generate`        | 512 MB | 5 min   | Image generation via Stability SD3.5        |
| `image_history`         | 128 MB | 1 min   | Session image history                       |
| `recall_memories`       | 256 MB | 5 min   | Retrieve from AgentCore Memory              |
| `analyze_patterns`      | 256 MB | 5 min   | Conversation pattern analysis               |
| `retrieve_user_profile` | 128 MB | 1 min   | DynamoDB customer lookup                    |
| `open_account`          | 256 MB | 5 min   | Account application intake                  |
| `data_sources`          | 128 MB | 30 s    | Data source listings                        |
| `sample_tool`           | 128 MB | 1 min   | Example tool template                       |

Feature-gated: `research_orchestrator` (Lambda Durable Functions, `features.durable_functions`).

### AgentCore Memory

3 strategy types (each feature-gated):

- **Episodic** (`features.episodic_memory`): Session-scoped with reflection
- **Semantic** (`features.semantic_memory`): Cross-session fact extraction
- **User Preference** (`features.user_preference_memory`): Research preferences and patterns

Event expiry: 30 days. Integrated via `AgentCoreMemorySessionManager` from `bedrock-agentcore` SDK.

### Knowledge Base

Single physical Bedrock KB (S3 Vectors backend with Nova Multimodal Embeddings, 1024-dim, FLOAT32, cosine) with three logical views tagged by `pipeline` metadata:

| Pipeline tag      | Writer                                        | Readers                                                               |
| ----------------- | --------------------------------------------- | --------------------------------------------------------------------- |
| `bistro_research` | Bistro Deep Dive (mode=research_execute)      | Bistro Deep Dive planner, Menu Designer, Report Archive, Voice Avatar |
| `open_research`   | Open Research (mode=generic_research_execute) | Open Research planner, Menu Designer, Report Archive, Voice Avatar    |
| `menu`            | Menu Builder (mode=menu)                      | AI Concierge (chatbot), Report Archive, Voice Avatar                  |

Mode → pipeline mapping is centralized in `patterns/utils/pipeline_scope.py::MODE_PIPELINE_CONFIG`:

```python
{
    "research":                  {"write": "bistro_research", "read_filter": ["bistro_research"]},
    "research_execute":          {"write": "bistro_research", "read_filter": ["bistro_research"]},
    "generic_research":          {"write": "open_research",   "read_filter": ["open_research"]},
    "generic_research_execute":  {"write": "open_research",   "read_filter": ["open_research"]},
    "menu":                      {"write": "menu",            "read_filter": ["bistro_research", "open_research"]},
    "chatbot":                   {"write": None,              "read_filter": ["menu"]},
    "archive_chat":              {"write": None,              "read_filter": None},  # no filter
}
```

The runtime injects read filter + write pipeline via a `PipelineScopeHook` (Strands `BeforeToolCallEvent`). The LLM cannot cross boundaries even if it tries.

**Voice Avatar** is the only experience whose scope is user-controlled. The frontend sends `kb_pipelines` in the presigned WebSocket URL query string (comma-separated) for the initial scope, and a `{type: "kbPipelinesChange", kbPipelines: [...]}` JSON message for mid-session changes. The avatar backend holds the selection in a single-element mutable list that the PipelineScopeHook reads on every tool call, so mid-session toggles apply to the very next `kb_search`.

**Ingestion**: S3 event notifications on reports bucket (`reports/*.pdf`, `menus/*.pdf`) trigger `kb_ingest` Lambda → reads `pipeline` from source object metadata (falling back to prefix-based inference; legacy `research` → `bistro_research`) → copies to kb-docs bucket with `pipeline=<value>` tag + `.metadata.json` sidecar → starts ingestion job.

**KB Reset**: available via REST API (`POST /kb-reset`).

### Verifying KB Filters

Quick smoke-test to confirm the filter shapes in CloudWatch logs:

```bash
# Filter by pipeline only (multi-value -> uses `in` operator)
aws lambda invoke --function-name <stack>-tool-kb_search \
  --cli-binary-format raw-in-base64-out \
  --payload '{"query":"wine pairings","pipelines":["menu"]}' \
  --client-context "ewogICJjdXN0b20iOiB7ImJlZHJvY2tBZ2VudENvcmVUb29sTmFtZSI6ICJ0ZXN0X19fa2Jfc2VhcmNoIn0KfQ==" out.json
# Expected log line:
#   Retrieving from KB <id> with filter: {'equals': {'key': 'pipeline', 'value': 'menu'}} ...

# Filter by user + multiple pipelines -> andAll + in
# The user clause comes from a verified Cognito JWT in
# client_context.custom.bedrockAgentCorePropagatedHeaders['x-customer-identity-assertion'],
# never from the payload; without one kb_search returns caller-scope-required.
# Payload: {"query":"cuisine trends","pipelines":["bistro_research","open_research"]}
# Expected filter (sub of the verified JWT as the user_id value):
#   {'andAll': [{'equals': {'key': 'user_id', 'value': 'alice'}},
#               {'in': {'key': 'pipeline', 'value': ['bistro_research','open_research']}}]}

# No filter at all (only when user_id missing AND pipelines empty)
# Expected log: "no user_id or pipelines provided, returning all docs (unfiltered)"
```

Run `python3 gateway/tools/kb_search/handler.py` locally for offline filter-shape verification (9 test cases, no AWS calls needed). Same offline smoke test exists for `gateway/tools/kb_ingest/handler.py` — it requires `KB_DOCS_BUCKET`, `KNOWLEDGE_BASE_ID`, `DATA_SOURCE_ID` env vars set to any stub value.

#### End-to-end runbook (after a stage deploy)

Confirms the logical views are actually siloed. Do each step in order; the following step depends on the previous producing the right tag.

1. **Bistro Deep Dive** → `/research`, approve the plan. Expected logs:
    - `pdf_generator: fmt=research pipeline=bistro_research user_id=yes`
    - `kb_ingest` copies the PDF with tag `pipeline=bistro_research` (check `aws s3api get-object-tagging --bucket <stack>-kb-docs-<account> --key generated/reports/...`)
2. **AI Concierge** → `/chat`, ask "what research do we have on the bistro?" Expected:
    - `kb_search` filter = `{"in": {"key": "pipeline", "value": ["menu"]}}` (plus `user_id` → `andAll`)
    - Result: no hits (the step-1 PDF is tagged `bistro_research`, outside the concierge's menu-only scope) — confirms isolation.
3. **Open Research** → `/research-studio`, approve the plan. Expected tag `pipeline=open_research` in the KB doc.
4. **Voice Avatar** → `/avatar`:
    - Default chips = All → `kb_search` filter = `{"in": {"key": "pipeline", "value": ["bistro_research", "open_research", "menu"]}}` (all three are surfaced).
    - Click chip "Menu only" → `kb_search` filter switches on the next call to `{"equals": {"key": "pipeline", "value": "menu"}}`.
    - Toggle All again → filter becomes the three-element `in` form.
5. **Report Archive** → `/archive`, ask "list every report". Expected:
    - No `pipelines` clause in the kb_search filter (only `user_id` equals, or no filter at all).
    - Result: all three pipelines' documents surface.

### Authentication

- **User → Runtime**: OIDC Authorization Code flow via Cognito. Frontend uses `react-oidc-context`.
- **Agent → Gateway**: M2M Client Credentials (OAuth2). Machine client secret in Secrets Manager. Token cached with 60s safety margin.
- **Gateway JWT**: Custom JWT authorizer validates M2M tokens via Cognito discovery URL.
- **Identity Pool**: SigV4 credentials for `bedrock-agentcore:InvokeAgent` and WebSocket streaming.

### Frontend App

React 19 + Vite 7 + TypeScript with Cloudscape Design System, Tailwind v4, Framer Motion, Zustand. Three.js for 3D avatar. ReactFlow for agent pipeline visualization.

Pages: Home, Research, Menu, Chat, Avatar. SSE streaming via `AgentCoreClient` + `useChatEngine`. Avatar uses separate WebSocket client (`AvatarWebSocketClient`).

Environment variables injected via CodeBuild at deploy time (prefixed with `VITE_`). For local dev, create a `.env` in the frontend workspace from the deployed stack outputs.

### Property Injectors (Blueprints)

Applied globally via `App({ propertyInjectors })` in `bin/app.ts`. Never duplicate these configs per-construct:

- **LogGroupInjector**: 3-month retention, DESTROY removal
- **FunctionLogGroupInjector**: Auto-creates LogGroup per Lambda
- **FunctionPlatformInjector**: ARM64 architecture, Node.js 22.x / Python 3.13 runtimes
- **BucketInjector**: Block all public access, enforce SSL, auto-delete + DESTROY removal

## Key Files

```
bin/app.ts                          # CDK entrypoint, applies property injectors
lib/stage.ts                        # ApplicationStage: 5 stacks + env var wiring
lib/common/feature-flags.ts         # Feature flags + model config from cdk.json
lib/stacks/shared.ts                # DynamoDB, S3, KB (S3 Vectors), Neptune
lib/stacks/auth.ts                  # Cognito, M2M client, WAF, Identity Pool
lib/stacks/backend/index.ts         # Gateway, Runtimes, Memory, Guardrails, Feedback API
lib/stacks/backend/agentcore-role.ts # Shared IAM role for both runtimes
lib/stacks/frontend/                # S3 + CloudFront + CodeBuild deployment
lib/common/constructs/stack.ts      # Custom Stack base class (auto projectId prefix)

patterns/orchestrator-agent/        # In-process multi-agent orchestrator (6 modes)
patterns/planner-agent/             # Research plan decomposition
patterns/researcher-agent/          # KB search + web search + citations
patterns/synthesizer-agent/         # Cross-reference → executive summary
patterns/pdf-writer-agent/          # 12-section PDF generation
patterns/avatar-agent/              # BidiAgent + Nova Sonic WebSocket
patterns/utils/                     # auth.py, ssm.py, heartbeat.py, responses_api.py, tool_guard.py (UserScopeHook), pipeline_scope.py (PipelineScopeHook + MODE_PIPELINE_CONFIG)

gateway/tools/{name}/               # Lambda tool handlers (handler.py + tool_spec.json)
```

## Configuration

### cdk.json Context

- `projectId`: Resource naming prefix (< 15 chars)
- `stackNameBase`: AgentCore naming prefix (< 35 chars)
- `accounts`: Stage → `{ id, region }` mapping (`id: null` → use deployer's account)
- `adminUserEmail`: Auto-create Cognito admin user (null to skip)
- `features`: Feature flag object (see below)
- `models`: Model ID overrides

### Feature Flags (`features` in cdk.json)

| Flag                     | Default      | Controls                                               |
| ------------------------ | ------------ | ------------------------------------------------------ |
| `avatar`                 | true         | Avatar Runtime (Nova Sonic)                            |
| `knowledge_base`         | true         | Bedrock KB deployment                                  |
| `kb_backend`             | "s3-vectors" | KB storage backend (`s3-vectors` or `opensearch`)      |
| `neptune`                | false        | Neptune Analytics (~$8/hr)                             |
| `episodic_memory`        | true         | AgentCore episodic memory strategy                     |
| `semantic_memory`        | true         | Semantic memory strategy                               |
| `user_preference_memory` | true         | User preference memory strategy                        |
| `durable_functions`      | false        | Lambda Durable Functions (research_orchestrator tool)  |
| `guardrails`             | true         | Bedrock Guardrails (chatbot mode)                      |
| `browser`                | true         | AgentCore Browser tool                                 |
| `sample_tool`            | false        | Throwaway word-counter tool registered with Gateway    |
| `tavus_avatar`           | true         | Tavus video avatar (needs a purchased Tavus key)       |
| `a2a`                    | true         | A2A fraud-research runtime + distinct M2M principal    |
| `policy`                 | true         | AgentCore Policy (Cedar) on the Gateway                |
| `policyMode`             | "LOG_ONLY"   | `LOG_ONLY` or `ENFORCE` (Cedar is default-deny)        |
| `harness`                | true         | AgentCore Harness ("Quick Assistant" managed loop)     |
| `agentcore_identity`     | true         | Gateway tokens via the Identity token vault            |
| `agentcore_evaluation`   | true         | Custom evaluator + online evaluation config            |
| `prompt_optimization`    | true         | Bedrock `OptimizePrompt` showcase                      |
| `bedrock_managed_eval`   | true         | Bedrock model-evaluation jobs for the catalog          |
| `agent_registry`         | false        | AWS Agent Registry (limited regional availability)     |
| `payments`               | false        | AgentCore Payments (needs a funded testnet wallet)     |
| `managed_web_search`     | false        | Managed Web Search connector (changes tool name)       |
| `a2a_parallel_research`  | false        | A2A section-researcher fan-out (in-process is default) |
| `sagemaker_model`        | false        | Custom SageMaker endpoint for the AI Agent             |
| `kb_multimodal`          | false        | Multimodal KB parsing (replaces the KB data source)    |

### Model Config (`models` in cdk.json)

| Key                    | Default                                    |
| ---------------------- | ------------------------------------------ |
| `orchestrator`         | `us.anthropic.claude-sonnet-4-6`           |
| `avatar_sonic`         | `amazon.nova-2-sonic-v1:0`                 |
| `avatar_tool_selector` | `amazon.nova-2-lite-v1:0`                  |
| `kb_embedding`         | `amazon.nova-2-multimodal-embeddings-v1:0` |

## Conventions

- **cdk-nag**: `AwsSolutionsChecks` applied to the entire stage in `lib/stage.ts`. Suppressions colocated with constructs.
- **Auth**: standard Cognito (`UserPool`/`UserPoolClient`) with self sign-up enabled. Internal federated-auth constructs were removed for this public build — do not reintroduce them here.
- **Monorepo workspaces**: Frontend is at `lib/stacks/frontend/app`. Use `-w frontend` for frontend commands.
- **Pre-commit hooks**: Husky + lint-staged runs Prettier/ESLint on TS and ruff on Python.
- **Tests**: Jest with ts-jest, test files expected in `test/` matching `**/*.test.ts` (directory not yet created).
- **SSM for cross-stack refs**: Stacks communicate via SSM Parameter Store, not CloudFormation outputs.
- **Tool handler pattern**: `gateway/tools/{name}/handler.py` receives MCP event, returns `{"content": [{"type": "text", "text": "..."}]}`.
- **Named imports, destructuring props, intermediate constructor variables** — assign to `this.*` at end of constructor.

## Known Constraints

- **AgentCore proxy timeout**: ~80s idle timeout. Heartbeat thread (`patterns/utils/heartbeat.py`) fires every 10s to keep SSE alive during long tool calls.
- **Synthesizer timeout**: Uses `read_timeout=1800` and `thinking_budget_tokens=10000` for extended analysis.
- **Nova Sonic region**: `us-east-1` only.
- **stackNameBase max length**: 35 chars (AgentCore runtime naming constraint).
- **IAM eventual consistency**: KB creation uses a 45s CustomResource waiter for IAM policy propagation.
- **SSE anti-buffering**: Orchestrator monkey-patches Starlette's `StreamingResponse` to add `X-Accel-Buffering: no` header for AgentCore's nginx proxy.
- **M2M token caching**: Cached with 60s safety margin before expiry. Uses Secrets Manager (not SSM) for client secret.
- **API Gateway needs an account-level CloudWatch role**: `disableCloudWatchRole` is true in `cdk.json`, so the `RestApi` constructs do not create one. The Auth stack creates the single `CfnAccount` + role instead (both Backend and TavusAvatar depend on Auth). Without it, any stage with `loggingLevel` fails with "CloudWatch Logs role ARN must be set in account settings to enable logging" — which only shows up in an account that has never had it set.
- **AgentCore Memory blocks rollback while CREATING**: `DeleteMemory` fails with "Memory is in transitional state CREATING", so a Backend failure during memory creation leaves the stack in `ROLLBACK_FAILED`. Wait for the memory to finish, then delete the stack and redeploy. Consider `--no-rollback` on first deploys.
- **Cedar policies reject a wildcard resource**: `CreatePolicy` refuses `permit(principal, action, resource);` — even with `validationMode: IGNORE_ALL_FINDINGS`. Constrain the resource to a specific `AgentCore::Gateway` resource or resource type. A rejected policy on an `ENFORCE` engine is the difference between permit-all and deny-all, so keep `policyMode: "LOG_ONLY"` until a complete permit set exists.
- **AgentCore Evaluations needs spans**: online evaluation reads CloudWatch `aws/spans`, so per-runtime Tracing + CloudWatch Transaction Search must be enabled or the evaluator has nothing to score.
- **Tavus secret is imported, not created**: the `TavusAvatar` stack references `/{stackNameBase}/tavus` by name. Create/populate it out of band; the worker idles until it exists.
- **Lambda cross-compilation**: Tool Lambdas with native deps use `--platform manylinux2014_aarch64 --only-binary :all:` for ARM64 bundling from macOS.
- **Cross-stack export removal**: If you remove a resource from Shared that Backend imports (via CloudFormation exports), deploy Backend first with `--exclusively` to remove the import, then deploy Shared to drop the export. Otherwise CloudFormation will fail with "Cannot delete export ... as it is in use".
