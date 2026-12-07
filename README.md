# Foodie - Serverless Food Ordering Platform

A full-stack food ordering application built with React and AWS. Users can browse restaurants, manage a cart, authenticate with JWT, pay through Stripe, and track orders. The platform uses API Gateway, AWS Lambda, DynamoDB, SQS, EventBridge, S3, and CloudFront, with an optional MCP-based AI assistant.

---

## Architecture Overview

```
+---------------------------------------------------------------------------+
|                              Client Layer                                 |
|  React 19 + Vite SPA --> CloudFront (HTTPS/CDN) --> S3 Static Hosting     |
|  includes a draggable ChatWidget (floating assistant button)              |
+------------------------------+------------------------+-------------------+
                                | REST (JSON)            | Webhook (chat message)
                                v                         v
+----------------------------------------------+   +----------------------------------------+
|              API Gateway (REST)               |   |   AI Central / Langflow flow           |
|  Public:   /restaurants, /auth/*, /webhooks   |   |   Webhook -> Parser (stringify) ->      |
|  JWT auth: /orders, /orders/user/{user_id}    |   |   Digital Coworker agent -> Chat Output |
|  Open*:    /mcp                                |   +--------------------+---------------------+
+---------------------+--------------------------+                        |
                       |                                                  | Streamable HTTP (MCP)
                       v                                                  v
        +-----------------------------+                    +----------------------------------+
        | Lambda (Python 3.12)        |                    |         MCP Server(s)             |
        | API container + workers     |                    |  read-only order/restaurant tools |
        +---------------+-------------+                    |  - foodie-mcp-server (Lambda)     |
                        |                                   |  - mcp-render-server (Render)     |
       +-----------+----+----+-----------+                  +-----------------+------------------+
       v           v         v           v                                    |
   DynamoDB    Upstash    Stripe API    SQS                                    v
   (4 tables)   Redis     (payments)  (new-users)              DynamoDB (orders, restaurants,
       ^         (cache)       |                                   menu_items - read-only)
       |                       | webhook
       |                       v
       |              payments-webhook
       |
       +-- EventBridge (daily) --> signup-digest
       +-- SQS --> welcome-notifier

* /mcp and the Render MCP endpoint currently accept unauthenticated requests - see
  "Current Limitations & Follow-ups".
```

CodeBuild builds the API Lambda image and pushes it to ECR.

**Request flow (order placement):**

1. Frontend sends `POST /orders` with a JWT in the `Authorization` header.
2. API Gateway invokes the **JWT authorizer** - verifies the token and attaches `user_id` to the request context.
3. The **API container Lambda** dispatches the request to the orders handler. It reads the verified identity (never trusts the client body), validates menu items against DynamoDB, creates a Stripe PaymentIntent, and stores the order as `pending_payment`.
4. Frontend confirms payment with Stripe.js using the returned `client_secret`.
5. Stripe calls `POST /webhooks/stripe`; **payments-webhook** verifies the signature and updates the order to `paid` or `payment_failed`.

**Request flow (AI assistant query):**

1. User clicks the **ChatWidget** floating button (draggable, position persisted in `localStorage`) and sends a message.
2. The frontend POSTs the message to the AI Central webhook (`VITE_CHAT_WEBHOOK_URL`), which triggers a Langflow flow: `Webhook -> Parser (stringify) -> Digital Coworker agent -> Chat Output`.
3. The **Digital Coworker** agent calls the connected **MCP toolset** (`get_recent_orders`, `get_spending_summary`, `get_order_status`, `get_top_rated_restaurants`, `get_restaurant_menu`) over Streamable HTTP as needed to answer the question.
4. The MCP server queries DynamoDB directly via `boto3` (bypassing the REST API layer entirely) and returns structured results to the agent.
5. The agent's response flows back through the webhook response to the ChatWidget.

---

## Services

### Frontend (`frontend/`)

| Component | Technology | Role |
|-----------|------------|------|
| SPA | React 19, Vite, React Router | Browse restaurants, cart, checkout, order history |
| State | React Context (`UserContext`, `CartContext`) | Auth session and cart persistence (cart is guest-accessible, keyed to the browser via `localStorage`, independent of login) |
| Payments | Stripe.js + `@stripe/react-stripe-js` | Client-side card confirmation |
| AI Assistant | `ChatWidget` component | Draggable floating chat button + panel; posts messages to the Langflow/AI Central webhook and renders the agent's replies |
| HTTP | Axios | API calls with JWT injected per request via a request interceptor |

Hosted on **S3** (static website) behind **CloudFront** for HTTPS and CDN caching. React Router deep links are handled via CloudFront/S3 404 -> `index.html` fallback. CloudFront caches responses for up to 1 hour (`default_ttl`), so deploys should invalidate the `/*` path to go live immediately (see Quick Start).

---

### API Layer

| Service | Purpose |
|---------|---------|
| **API Gateway (REST)** | Single entry point; routes HTTP methods to Lambdas; CORS preflight on browser-facing routes |
| **JWT Authorizer** | TOKEN authorizer on protected order routes; 5-minute result cache; returns verified `user_id` in authorizer context |

#### API Routes

| Method | Path | Lambda | Auth |
|--------|------|--------|------|
| `GET` | `/restaurants` | API container Lambda (`restaurants` handler) | Public |
| `GET` | `/restaurants/{id}` | API container Lambda (`restaurants` handler) | Public |
| `POST` | `/auth/login` | API container Lambda (`auth` handler) | Public |
| `POST` | `/auth/signup` | API container Lambda (`auth` handler) | Public |
| `POST` | `/orders` | API container Lambda (`orders` handler) | JWT |
| `GET` | `/orders/user/{user_id}` | API container Lambda (`orders` handler) | JWT |
| `POST` | `/webhooks/stripe` | payments-webhook | Stripe signature |
| `POST` | `/mcp` | mcp-server | None (open - see limitations) |

#### CORS

Every browser-facing route has an `OPTIONS` preflight (MOCK integration) returning `Access-Control-Allow-Origin: *`. The allow-list for `Access-Control-Allow-Headers` includes `Authorization` on every route the frontend's axios instance can reach - including public ones like `/restaurants` - because the frontend's request interceptor unconditionally attaches a bearer token whenever the user is logged in, regardless of whether the target route requires it. A preflight that only allows `Content-Type` would block those requests client-side even though the Lambda itself doesn't require auth. `/orders` additionally allows `Idempotency-Key`.

---

### Lambda Functions (`lambda-functions/`)

| Deployed function / handler | Trigger | Responsibility |
|-----------------------------|---------|----------------|
| **`foodie-api-container`** (`api`, `auth-login`, `restaurants-api`, `orders-api` source) | API Gateway | One Lambda container image dispatches auth, restaurant, and order HTTP routes to their existing Python handlers |
| **jwt-authorizer** | API Gateway | Validate JWT signature and expiry; attach verified `user_id` to the request context |
| **payments-webhook** | API Gateway | Verify Stripe webhook signatures and update order status |
| **welcome-notifier** | SQS | Process signup events asynchronously |
| **signup-digest** | EventBridge (daily) | Report the registered-user count |
| **seed-restaurants** | Manual invoke | Populate sample restaurants and menu items |

The container image is built from `lambda-functions/api/Dockerfile`. The dispatcher is in `lambda-functions/api/lambda_function.py`; it loads the `auth-login`, `restaurants-api`, or `orders-api` handler based on the API Gateway request. These are grouped for the HTTP API only. The JWT authorizer, Stripe webhook, queue consumer, scheduled job, and seed job remain separate functions because they have different triggers or responsibilities.

The API container image is built by **CodeBuild**, stored in **ECR**, and deployed to Lambda. The other functions are separate deployments. The current Terraform configuration describes the original separate API Lambda integrations; it does not yet manage the manually created container Lambda, ECR/CodeBuild setup, or console-updated API Gateway integrations.

---

### MCP / AI Assistant Layer

The same MCP server implementation is deployed two ways, both exposing five read-only tools (`get_recent_orders`, `get_spending_summary`, `get_order_status`, `get_top_rated_restaurants`, `get_restaurant_menu`) backed directly by DynamoDB via `boto3`:

| Deployment | Location | Transport | Runtime |
|------------|----------|-----------|---------|
| **AWS Lambda** | `mcp-server/`, `POST /mcp` on the existing API Gateway | Lambda proxy | Python 3.12, `foodie-mcp-server-role` (least-privilege: `GetItem`/`Query`/`Scan` on orders/restaurants/menu_items only - no `users` table access, no write actions) |
| **Standalone (Render)** | `mcp-render-server/server.py` | Streamable HTTP (`mcp.server.mcpserver.MCPServer`, mounted at `/mcp`) | Python, own IAM user with the same read-only DynamoDB scope, credentials supplied via Render environment variables |

The Render deployment additionally exposes a `GET /health` route (via `custom_route`) so Render's health checks get a `200` instead of a `404` against the MCP server's only other route.

**Langflow / AI Central flow:** a flow wires these tools into a conversational agent:

```
Webhook  ->  Parser (Stringify)  ->  Digital Coworker (agent + MCP Tools)  ->  Chat Output
```

The agent ("Digital Coworker") is instructed to only use a verified `user_id` from its session context for personalized tools, and to never trust a `user_id` appearing in the free-text conversation - since the flow currently has no JWT-verification step, this instruction is the only thing standing between a request and calling `get_recent_orders`/`get_spending_summary`/`get_order_status` for an arbitrary user (see limitations below).

**Frontend integration:** the `ChatWidget` component POSTs `{ message, session_id }` to the flow's webhook URL and renders whatever text field comes back in the response.

---

### Data Stores

| Store | Table / Key Design | Used By |
|-------|-------------------|---------|
| **DynamoDB - restaurants** | PK: `id` | restaurants-api, orders-api, seed-restaurants, mcp-server |
| **DynamoDB - menu_items** | PK: `restaurant_id`, SK: `menu_item_id` | restaurants-api, orders-api, mcp-server |
| **DynamoDB - orders** | PK: `user_id`, SK: `order_id`; GSI on `payment_intent_id` | orders-api, payments-webhook, mcp-server |
| **DynamoDB - users** | PK: `email` | auth-login, signup-digest |
| **Upstash Redis** | REST API; keys `restaurants:all`, `restaurant:{id}` | restaurants-api (read-through cache) |

All DynamoDB tables use **PAY_PER_REQUEST** billing - no provisioned capacity to manage. The MCP server reads these tables directly via `boto3`, bypassing `restaurants-api`/`orders-api` and their Upstash cache layer entirely.

---

### Messaging & Scheduling

| Service | Resource | Flow |
|---------|----------|------|
| **SQS** | `foodie-new-users` | API container's auth handler -> queue -> welcome-notifier (batch size 10) |
| **EventBridge** | `rate(1 day)` rule | signup-digest daily user count report |

---

### External Integrations

| Service | Usage |
|---------|-------|
| **Stripe** | PaymentIntent creation (orders-api); webhook-driven status updates (payments-webhook); test-mode card payments in frontend |
| **Upstash Redis** | External serverless cache for restaurant reads - reduces DynamoDB scan/query load |
| **Langflow / AI Central** | Hosts the conversational agent flow that the ChatWidget talks to; orchestrates MCP tool calls against the MCP server |

---

### Infrastructure and deployment

The `terraform/` directory contains Terraform definitions for the original AWS stack, including the data stores, API Gateway, static hosting, and separate Lambda functions. The current container deployment is configured manually in the AWS Console:

- **Build:** CodeBuild uses the root `buildspec.yml` to build `lambda-functions/api/Dockerfile`.
- **Image registry:** ECR stores the `foodie-api` container image (the repository name can be changed in `buildspec.yml`).
- **HTTP compute:** Lambda runs the image as `foodie-api-container`; API Gateway routes the auth, restaurants, and orders methods to it.
- **Other compute:** The JWT authorizer, Stripe webhook, SQS consumer, EventBridge job, and seed function remain separate Lambda functions.
- **Data and frontend:** DynamoDB, SQS, S3, and CloudFront are existing application resources and should be reused.
- **Credentials:** Keep JWT, Stripe, and Upstash secrets in Lambda environment variables or a secrets manager. Never commit secrets or Terraform state.

**Terraform and manual AWS configuration are not currently in sync.** In particular, the Terraform API Gateway integrations still refer to the original separate API Lambdas. A later `terraform apply` can restore those integrations or otherwise conflict with console changes. Do not apply Terraform after the manual migration without first updating and reviewing the Terraform configuration.

---

## Key Design Highlights

### Security-first auth and payments

- **Passwords** hashed with PBKDF2 (600,000 iterations) and per-user salt; compared with `hmac.compare_digest`.
- **JWTs** are HS256-signed, 1-hour TTL; protected routes use a dedicated authorizer Lambda with minimal IAM scope.
- **Order identity** comes from authorizer context - the API never trusts `user_id` from the request body.
- **Payment truth** comes only from Stripe webhooks with signature verification and replay protection (5-minute timestamp window). The frontend cannot mark an order as paid.

### Event-driven decoupling

Signup publishes to SQS so the HTTP response is not blocked by welcome-email logic. EventBridge runs periodic digest jobs independent of user traffic. This pattern scales side-effects without slowing the critical path.

### Cache with graceful degradation

Restaurant listings and details are cached in Upstash Redis for 60 seconds. Cache failures are logged and silently fall back to DynamoDB - a broken cache never breaks a user request.

### Least-privilege IAM

The Terraform-managed functions use scoped roles/policies rather than one monolithic role. The manually created API container Lambda also needs its own execution role with only the permissions its handlers need:

- **API container role** - CloudWatch Logs; DynamoDB `GetItem`, `PutItem`, `Query`, and `Scan` on the users, restaurants, menu-items, and orders tables; `sqs:SendMessage` on the new-users queue
- **JWT authorizer role** - CloudWatch Logs only
- **Payments webhook role** - Query/UpdateItem on the orders table only
- **MCP server role** - GetItem/Query/Scan on orders, restaurants, and menu-items only; deliberately excludes the `users` table and all write actions

### AI assistant scoped to read-only tools

The MCP server is intentionally limited to five read-only tools with no path to placing orders, changing account data, or touching the `users` table - the blast radius of a prompt-injected or misused agent call is capped at "can read order/restaurant data," never "can act on the user's behalf."

### Serverless economics

No servers, no connection pools, no always-on cost. DynamoDB on-demand, Lambda per-invocation billing, and S3/CloudFront static hosting keep the stack suitable for learning projects and low-traffic production workloads.

### Infrastructure as code and manual deployment

Terraform manages the resources defined under `terraform/`, but the container image pipeline and API Gateway integration changes described below are currently configured in the AWS Console. Keep this distinction in mind: a Terraform apply can revert console-managed integration changes.

---

## Current Limitations & Follow-ups

- **`/mcp` (Lambda) and the Render MCP endpoint are both unauthenticated.** Anyone with the URL can call any of the five tools for any `user_id`. Access control today rests entirely on an instruction in the agent's prompt ("never trust a user_id from the conversation text") rather than any enforced check - the same JWT-authorizer pattern already used for `/orders` should be extended here before this handles real user data.
- **The chat webhook's request/response schema is unconfirmed.** `ChatWidget`/`api.js` POST `{ message, session_id }` and try several likely response field names (`message`, `output`, `text`, `response`); this should be replaced with the actual AI Central webhook contract once verified.
- **Two parallel MCP deployments exist** (Lambda + Render) serving the same tools. Worth deciding whether both are needed long-term or whether one should be retired once the Langflow integration settles on a single target.
- **Cart persistence is login-agnostic.** `CartContext` stores items in `localStorage` keyed to the browser, not the account - it survives logout and is shared by any user of that browser/profile.

---

## Project Structure

```
Serverless-Food-Ordering-Platform/
├── frontend/              # React SPA (Vite)
│   ├── src/
│   │   ├── pages/         # Home, RestaurantDetail, Cart, Orders, Login, Signup
│   │   ├── components/    # Navbar, RestaurantCard, MenuItemCard, ChatWidget
│   │   ├── context/       # UserContext, CartContext
│   │   └── api.js         # Axios client + JWT interceptor + chat webhook client
├── lambda-functions/
│   ├── api/                 # Lambda container dispatcher, Dockerfile, requirements
│   ├── auth-login/
│   ├── restaurants-api/
│   ├── orders-api/
│   ├── payments-webhook/
│   ├── jwt-authorizer/
│   ├── welcome-notifier/
│   ├── signup-digest/
│   └── seed-restaurants/
├── mcp-server/             # MCP server source
├── buildspec.yml           # CodeBuild Docker build and ECR push instructions
├── mcp-render-server/      # Standalone MCP server, deployed to Render
│   ├── server.py
│   ├── requirements.txt
│   └── .env.example
└── terraform/              # Terraform definitions for the original AWS stack
```

---

## Quick Start

### AWS Console: build and deploy the API container

Use the same AWS Region for ECR, CodeBuild, Lambda, API Gateway, and the existing DynamoDB/SQS resources. The current buildspec expects a private ECR repository and builds from the `lambda-functions` directory.

1. **Create the ECR repository.** In **Amazon ECR → Private repositories**, create the repository named in `REPOSITORY_URI` in `buildspec.yml` (currently `foodie-container`).
2. **Check the buildspec.** Keep `buildspec.yml` at the repository root. Set `REPOSITORY_URI` to your ECR repository URI, commit the file, and push it to the branch CodeBuild will build.
3. **Create the CodeBuild project.** Connect the GitHub repository and branch, use the root `buildspec.yml`, choose a Linux x86_64 standard environment, and enable **Privileged** mode for Docker.
4. **Grant CodeBuild ECR permissions.** Its service role needs `ecr:GetAuthorizationToken` and image-upload permissions scoped to the target repository.
5. **Build the image.** Start a build in CodeBuild. Confirm it succeeds and that the commit-based image tag appears under **ECR → Repositories → Images**.
6. **Create the Lambda function.** Choose **Lambda → Create function → Container image**, select the pushed ECR image, use x86_64 architecture, and configure an execution role with CloudWatch Logs, the needed DynamoDB permissions, and `sqs:SendMessage` on the signup queue.
7. **Configure environment variables.** Set `TABLE_NAME`, `NEW_USER_QUEUE_URL`, `JWT_SECRET`, `RESTAURANTS_TABLE`, `MENU_ITEMS_TABLE`, `ORDERS_TABLE`, `STRIPE_SECRET_KEY`, `UPSTASH_REDIS_REST_URL`, and `UPSTASH_REDIS_REST_TOKEN`. Use the exact names/values from the existing resources and Lambdas; the JWT secret must match the JWT authorizer's secret. Do not put secret values in source control.
8. **Test the Lambda.** Test a public `GET /restaurants` API Gateway proxy event before changing the live API integrations.
9. **Update API Gateway.** For `POST /auth/login`, `POST /auth/signup`, `GET /restaurants`, `GET /restaurants/{id}`, `POST /orders`, and `GET /orders/user/{user_id}`, set the Lambda proxy integration to the container Lambda. Keep the existing JWT authorizer on both orders methods. Leave `OPTIONS` methods and `POST /webhooks/stripe` unchanged.
10. **Deploy the API.** Deploy API Gateway to the existing `prod` stage, then test restaurant, auth, and authenticated order routes.
11. **Deploy future image versions.** CodeBuild pushes a new commit-based image tag, but pushing does not update Lambda automatically. Select the new tag under the Lambda function's **Deploy new image** action and deploy it.

The API container is only for the HTTP auth, restaurant, and order handlers. Do not route the Stripe webhook, JWT authorizer, SQS consumer, scheduled job, or seed invocation to this container.

### Existing infrastructure and data

Reuse your existing AWS resources. Do not create duplicate tables or queues just for the container migration. Terraform outputs and the AWS Console can be used to find the API URL, DynamoDB table names, SQS queue URL, S3 bucket, and CloudFront distribution.

The container image currently uses Lambda's Python 3.12 base image; it is **not an ECS web-server image**. ECS would require an HTTP-server application/container and a separate deployment design.

### Optional: configure Stripe and seed data

Invoke **seed-restaurants** once from the Lambda console if the restaurants/menu tables have not been seeded. Register the existing API URL's `/prod/webhooks/stripe` endpoint with Stripe for `payment_intent.succeeded` and `payment_intent.payment_failed`; keep that route connected to the separate payments-webhook Lambda.

### Optional: deploy the standalone MCP server (Render)

```bash
cd mcp-render-server
cp .env.example .env   # fill in real values, then paste into Render's Environment tab
```

Set `ORDERS_TABLE`, `RESTAURANTS_TABLE`, `MENU_ITEMS_TABLE` (from the Terraform outputs / DynamoDB console), `AWS_REGION`, and `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY` for a dedicated IAM user scoped to `GetItem`/`Query`/`Scan` on those three tables. Deploy from the connected GitHub repo; Render injects `PORT` automatically.

### Optional: point the Langflow/AI Central flow at the MCP server

In the flow's **MCP Tools** node, connect to the Render URL's `/mcp` endpoint using the **Streamable HTTP** transport (not SSE). Set the **Digital Coworker** agent's instructions to use the connected tools and to only trust a verified `user_id` from session context, never one typed in chat.

### Build and deploy frontend

```bash
cd frontend
echo "VITE_API_URL=<api_gateway_url>" > .env
echo "VITE_STRIPE_PUBLISHABLE_KEY=pk_test_..." >> .env
echo "VITE_CHAT_WEBHOOK_URL=<ai-central-webhook-url>" >> .env
npm install
npm run build
aws s3 sync dist/ s3://<s3_bucket_name> --delete
aws cloudfront create-invalidation --distribution-id <cloudfront-distribution-id> --paths "/*"
```

The invalidation step matters: CloudFront caches responses for up to an hour by default, so without it a fresh deploy can appear not to have taken effect.

Open the **CloudFront URL** for the frontend.

---

## Environment Variables

### Terraform (`terraform.tfvars`)

| Variable | Description |
|----------|-------------|
| `jwt_secret` | HMAC secret for JWT signing |
| `stripe_secret_key` | Stripe secret API key (`sk_test_...`) |
| `stripe_webhook_secret` | Stripe webhook signing secret (`whsec_...`) |
| `upstash_redis_rest_url` | Upstash REST endpoint |
| `upstash_redis_rest_token` | Upstash REST token |

### API container Lambda

These are environment-variable **names**, not literal values. Set them on the `foodie-api-container` function using values from your existing AWS resources and Lambda configuration. The DynamoDB table and SQS queue names must match exactly. `JWT_SECRET` must be the same secret used by both the auth handler and JWT authorizer.

| Variable | Value source / purpose |
|----------|------------------------|
| `TABLE_NAME` | Existing users DynamoDB table |
| `NEW_USER_QUEUE_URL` | Existing new-users SQS queue URL |
| `JWT_SECRET` | Shared JWT signing/verification secret |
| `RESTAURANTS_TABLE` | Existing restaurants DynamoDB table |
| `MENU_ITEMS_TABLE` | Existing menu-items DynamoDB table |
| `ORDERS_TABLE` | Existing orders DynamoDB table |
| `STRIPE_SECRET_KEY` | Stripe secret key used by the orders handler |
| `UPSTASH_REDIS_REST_URL` | Upstash Redis REST endpoint |
| `UPSTASH_REDIS_REST_TOKEN` | Upstash Redis REST token |

### Frontend (`frontend/.env`)

| Variable | Description |
|----------|-------------|
| `VITE_API_URL` | API Gateway invoke URL (from `terraform output`) |
| `VITE_STRIPE_PUBLISHABLE_KEY` | Stripe publishable key for Stripe.js |
| `VITE_CHAT_WEBHOOK_URL` | Langflow/AI Central webhook URL that triggers the assistant flow |

### MCP Server - Render (`mcp-render-server/.env`)

| Variable | Description |
|----------|-------------|
| `ORDERS_TABLE`, `RESTAURANTS_TABLE`, `MENU_ITEMS_TABLE` | DynamoDB table names (must match exactly, case-sensitive) |
| `AWS_REGION` | Region the tables are deployed in |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | Credentials for a dedicated IAM user scoped to read-only access on the three tables above (Render has no AWS IAM role integration, so explicit credentials are required) |

---

## Tech Stack Summary

| Layer | Technologies |
|-------|-------------|
| Frontend | React 19, Vite 8, React Router 7, Axios, Stripe.js |
| Backend | Python 3.12, AWS Lambda, API Gateway |
| AI / Agents | MCP (Model Context Protocol) via `mcp.server.mcpserver`, Langflow (Aptean AI Central) |
| Database | Amazon DynamoDB |
| Cache | Upstash Redis (REST) |
| Payments | Stripe PaymentIntents + Webhooks |
| Messaging | Amazon SQS, Amazon EventBridge |
| Hosting | Amazon S3, Amazon CloudFront, Render (MCP server) |
| IaC | Terraform (AWS provider ~> 5.0) |
