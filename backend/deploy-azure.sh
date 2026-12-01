#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────
# Deploy the DrawToPlay backend to Azure Container Apps
# (Consumption plan, scales to zero → effectively free at low traffic).
#
# Image is pushed to GHCR (free) instead of Azure Container Registry
# (~US$5/month). Logs go nowhere (no Log Analytics bill).
#
# Prereqs (one-time):
#   brew install azure-cli && az login
#   gh auth refresh -s write:packages
#   cp backend/.env.azure.example backend/.env.azure   # then fill it in
#
# Run:  bash backend/deploy-azure.sh      (re-run to redeploy)
# ─────────────────────────────────────────────────────────────
set -euo pipefail
cd "$(dirname "$0")"   # backend/

RG=drawtoplay-rg
LOCATION=japaneast   # Azure for Students allows only JP/IN/ID regions; Gemini rejects Azure Indonesia Central egress IPs
ENV_NAME=drawtoplay-env
APP=drawtoplay-api
GH_USER=chingyu13
PKG=drawtoplay-backend
IMAGE=ghcr.io/$GH_USER/$PKG:$(date +%Y%m%d-%H%M%S)

[ -f .env.azure ] || { echo "Missing backend/.env.azure (copy .env.azure.example)"; exit 1; }
set -a; . ./.env.azure; set +a
for v in OPENAI_API_KEY SPOTIFY_CLIENT_ID SPOTIFY_CLIENT_SECRET \
         DB_HOST DB_PORT DB_NAME DB_USER DB_PASSWORD ALLOWED_ORIGINS; do
  [ -n "${!v:-}" ] || { echo "$v is empty in backend/.env.azure"; exit 1; }
done

echo "── 1/4 build + push $IMAGE"
gh auth token | docker login ghcr.io -u "$GH_USER" --password-stdin
docker buildx build --platform linux/amd64 \
  --label org.opencontainers.image.source=https://github.com/$GH_USER/GenAI_DrawToPlay \
  -t "$IMAGE" --push .

echo "── 2/4 resource group + Container Apps environment"
az extension add --name containerapp --upgrade --only-show-errors
az provider register --namespace Microsoft.App --wait
az group create -n $RG -l $LOCATION -o none
az containerapp env show -n $ENV_NAME -g $RG -o none 2>/dev/null \
  || az containerapp env create -n $ENV_NAME -g $RG -l $LOCATION \
       --logs-destination none -o none

SECRETS=(
  "openai-api-key=$OPENAI_API_KEY"
  "spotify-client-secret=$SPOTIFY_CLIENT_SECRET"
  "db-password=$DB_PASSWORD"
)
[ -n "${GEMINI_API_KEY:-}" ] && SECRETS+=("gemini-api-key=$GEMINI_API_KEY")
ENV_VARS=(
  OPENAI_API_KEY=secretref:openai-api-key
  SPOTIFY_CLIENT_SECRET=secretref:spotify-client-secret
  DB_PASSWORD=secretref:db-password
  "SPOTIFY_CLIENT_ID=$SPOTIFY_CLIENT_ID"
  "DB_HOST=$DB_HOST" "DB_PORT=$DB_PORT" "DB_NAME=$DB_NAME" "DB_USER=$DB_USER"
  "ALLOWED_ORIGINS=$ALLOWED_ORIGINS"
  TRUST_PROXY=true   # Container Apps ingress sets X-Forwarded-For
)
# Optional Gemini fallback for when OpenAI fails (agent.py)
[ -n "${GEMINI_API_KEY:-}" ] && ENV_VARS+=(GEMINI_API_KEY=secretref:gemini-api-key "GEMINI_MODEL=${GEMINI_MODEL:-gemini-3.1-flash-lite}")

echo "── 3/4 container app"
if az containerapp show -n $APP -g $RG -o none 2>/dev/null; then
  az containerapp secret set -n $APP -g $RG --secrets "${SECRETS[@]}" -o none
  az containerapp update -n $APP -g $RG --image "$IMAGE" \
    --set-env-vars "${ENV_VARS[@]}" -o none
else
  VIS=$(gh api "/users/$GH_USER/packages/container/$PKG" --jq .visibility 2>/dev/null || echo unknown)
  if [ "$VIS" != public ]; then
    echo
    echo "First deploy: the GHCR package is '$VIS', so Azure can't pull it yet."
    echo "Make it public (no secrets in the image; .env* is dockerignored), then re-run:"
    echo "  https://github.com/users/$GH_USER/packages/container/$PKG/settings"
    exit 1
  fi
  # max-replicas 1: chat memory and rate limiting live in process memory (agent.py, main.py).
  az containerapp create -n $APP -g $RG --environment $ENV_NAME --image "$IMAGE" \
    --ingress external --target-port 8080 \
    --cpu 0.5 --memory 1.0Gi --min-replicas 0 --max-replicas 1 \
    --secrets "${SECRETS[@]}" --env-vars "${ENV_VARS[@]}" -o none
fi

echo "── 4/4 health check (first hit is a cold start)"
FQDN=$(az containerapp show -n $APP -g $RG --query properties.configuration.ingress.fqdn -o tsv)
curl -fsS --max-time 90 "https://$FQDN/health" && echo
echo "API: https://$FQDN   ← put this in frontend/app.js DEPLOYED_API_BASE"
