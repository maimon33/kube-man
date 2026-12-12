#!/usr/bin/env bash
set -u

requested_context="${1:-}"
source_config="$HOME/.kube/config"
working_dir="$HOME/.kubeman"
working_config="$working_dir/kubeconfig"
# Contexts created in Administration → Cluster connections (written by kubeman-aws).
managed_config="$working_dir/managed-kubeconfig"

mkdir -p "$working_dir"
chmod 700 "$working_dir"

if [[ -f "$source_config" ]]; then
  temp_config="$working_dir/kubeconfig.new"
  cp "$source_config" "$temp_config"
  chmod 600 "$temp_config"
  mv "$temp_config" "$working_config"
fi

# The writable copy comes first so `kubectl config use-context` writes there and
# never into the generated file (kubectl writes to the first file that exists).
if [[ ! -f "$working_config" ]]; then
  printf 'apiVersion: v1\nkind: Config\n' > "$working_config"
  chmod 600 "$working_config"
fi
export KUBECONFIG="$working_config:$managed_config"

if [[ -n "$requested_context" && "$requested_context" =~ ^[A-Za-z0-9._:@/-]+$ ]] \
  && kubectl config get-contexts -o name 2>/dev/null | grep -Fqx -- "$requested_context"; then
  kubectl config use-context "$requested_context" >/dev/null 2>&1
  export KUBEMAN_CONTEXT="$requested_context"
else
  current_context="$(kubectl config current-context 2>/dev/null || true)"
  export KUBEMAN_CONTEXT="${current_context:-$requested_context}"
  if [[ -n "$requested_context" && "$requested_context" != "${current_context:-}" ]]; then
    printf '\033[38;5;214mKubeMan: "%s" has no kubeconfig context yet (Administration → Cluster connections → Get kubeconfig); using "%s".\033[0m\n' \
      "$requested_context" "${current_context:-no-context}"
  fi
fi

# Say how kubectl reaches this cluster, and check a tunnel's port from here
# (the terminal reaches tunnels over the network, at kubeman-aws:<port>).
server="$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}' 2>/dev/null || true)"
if [[ "$server" =~ ^https://(kubeman-aws|${KUBEMAN_TUNNEL_HOST:-kubeman-aws}):([0-9]+)$ ]]; then
  tunnel_host="${BASH_REMATCH[1]}" tunnel_port="${BASH_REMATCH[2]}"
  if timeout 3 bash -c "</dev/tcp/$tunnel_host/$tunnel_port" 2>/dev/null; then
    printf '\033[38;5;244mKubeMan: %s → tunnel %s:%s\033[0m\n' "$KUBEMAN_CONTEXT" "$tunnel_host" "$tunnel_port"
  else
    printf '\033[38;5;214mKubeMan: the tunnel for "%s" (%s:%s) is not reachable. Check its status in Administration → Cluster connections.\033[0m\n' \
      "$KUBEMAN_CONTEXT" "$tunnel_host" "$tunnel_port"
  fi
elif [[ -n "$server" ]]; then
  printf '\033[38;5;244mKubeMan: %s → %s\033[0m\n' "$KUBEMAN_CONTEXT" "$server"
fi

exec bash --rcfile /home/operator/.bashrc -i
