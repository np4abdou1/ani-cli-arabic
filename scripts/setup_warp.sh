#!/usr/bin/env bash
# Only the checker uses the loopback proxy. Git and the runner stay on their normal route.
set -euo pipefail
key=/usr/share/keyrings/cloudflare-warp-archive-keyring.gpg
curl -fsSL --retry 2 https://pkg.cloudflareclient.com/pubkey.gpg | sudo gpg --yes --dearmor --output "$key"
echo "deb [signed-by=$key] https://pkg.cloudflareclient.com/ $(lsb_release -cs) main" | sudo tee /etc/apt/sources.list.d/cloudflare-client.list
sudo apt-get update -o Dir::Etc::sourcelist=/etc/apt/sources.list.d/cloudflare-client.list -o Dir::Etc::sourceparts=- -o APT::Get::List-Cleanup=0
sudo apt-get install -y --no-install-recommends cloudflare-warp
sudo systemctl start warp-svc
warp() { timeout 25 warp-cli --accept-tos "$@"; }
for i in {1..10}; do
  if warp status >/dev/null 2>&1; then break; fi
  sleep 1
done
warp registration new
warp mode proxy
warp proxy port 40000
warp connect
proxy=socks5h://127.0.0.1:40000
for i in {1..8}; do
  if curl -fsS --max-time 6 --proxy "$proxy" https://www.cloudflare.com/cdn-cgi/trace | grep -Eq '^warp=(on|plus)$'; then
    echo "Verified Cloudflare WARP proxy"
    echo "proxy=$proxy" >> "$GITHUB_OUTPUT"
    exit 0
  fi
  sleep 2
done
echo "::warning::WARP trace failed. Using direct checks."
exit 1
