.PHONY: edit-secrets
edit-secrets:
	@ansible-vault edit --vault-password-file .password secrets/secrets.yml

.PHONY: sync-wireguard
sync-wireguard:
	@ansible-playbook -i inventory/ -e "base_dir=$$(pwd)" -e @secrets/secrets.yml --ask-become-pass --vault-password-file .password playbooks/sync-wireguard.yml

.PHONY: sync-bird
sync-bird:
	@ansible-playbook -i inventory/ -e "base_dir=$$(pwd)" -e @secrets/secrets.yml --ask-become-pass --vault-password-file .password playbooks/sync-bird.yml

.PHONY: render-config
render-config:
	@echo "Rendering configuration files..."
	@cat .password | uv run --project=render/ --active render/render_config.py

.PHONY: render-terraform
render-terraform:
	@echo "Rendering Terraform files from inventory and secrets..."
	@cat .password | uv run --project=render/ --active render/render_terraform.py

.PHONY: render
render: render-config render-terraform

.PHONY: sync-config
sync-config: render
	@ansible-playbook -e "base_dir=$$(pwd)" -i inventory/ playbooks/sync-config.yml

# Deploy one service: `make deploy SERVICE=grafana`, `make deploy SERVICE=alloy HOST=ixpcdg01`.
# HOST=all goes host by host. PLAN=1 only shows the plan. CONFIRM=<plan ID> replaces
# the prompt. LOCAL=1 accepts files that differ from origin/main.
.PHONY: deploy
deploy:
	@test -n "$(SERVICE)" || { echo "Usage: make deploy SERVICE=<container> [HOST=<host>|all] [PLAN=1]"; exit 1; }
	@uv run --project=render/ ops/deploy.py "$(SERVICE)" --host "$(HOST)" --confirm "$(CONFIRM)" \
		$(if $(PLAN),--plan) $(if $(LOCAL),--local)

# Read-only health checks. For changes made outside `make deploy` (BIRD, WireGuard):
# verify-baseline, make the change, verify-compare.
.PHONY: verify
verify:
	@uv run --project=render/ ops/verify.py check

.PHONY: verify-baseline
verify-baseline:
	@uv run --project=render/ ops/verify.py snapshot -o .verify/baseline.json

.PHONY: verify-compare
verify-compare:
	@uv run --project=render/ ops/verify.py check --baseline .verify/baseline.json --wait 300

.PHONY: test-ops
test-ops:
	@uv run --project=render/ python -m unittest discover -s ops

# Encrypted backups of the local Terraform state on two servers. `make deploy`
# makes one itself: run backup-state after using Terraform by hand.
.PHONY: backup-state
backup-state:
	@uv run --project=render/ ops/state.py backup

.PHONY: list-state-backups
list-state-backups:
	@uv run --project=render/ ops/state.py list

# FILE=<name> picks an older backup, FORCE=1 replaces a newer local state.
.PHONY: restore-state
restore-state:
	@uv run --project=render/ ops/state.py restore --file "$(FILE)" $(if $(FORCE),--force)

.PHONY: apply
apply: sync-config
	@terraform -chdir=./terraform apply -auto-approve

.PHONY: destroy
destroy:
	@terraform -chdir=./terraform destroy -auto-approve

# VLT Server Automation
.PHONY: vlt-infrastructure
vlt-infrastructure:
	@echo "==> Provisioning VLT infrastructure (Vultr servers + DNS)..."
	@terraform -chdir=./terraform apply -auto-approve -target=module.vlt_server

.PHONY: vlt-setup
vlt-setup: render-config
	@echo "==> Running VLT server setup playbooks..."
	@echo "Note: You will be prompted for the root password from Vultr console."
	@echo ""
	@ANSIBLE_HOST_KEY_CHECKING=False ansible-playbook -k -i inventory/ \
		-e "base_dir=$$(pwd)" -e @secrets/secrets.yml -e 'ansible_user=root' \
		--vault-password-file .password \
		playbooks/install-user.yml --limit vlt
	@echo ""
	@echo "==> User created. Running remaining setup as nxthdr user..."
	@ANSIBLE_HOST_KEY_CHECKING=False ansible-playbook -i inventory/ \
		-e "base_dir=$$(pwd)" --ask-become-pass \
		playbooks/install-docker.yml --limit vlt
	@ANSIBLE_HOST_KEY_CHECKING=False ansible-playbook -i inventory/ \
		-e "base_dir=$$(pwd)" --become \
		playbooks/install-hsflowd.yml --limit vlt
	@ANSIBLE_HOST_KEY_CHECKING=False ansible-playbook -i inventory/ \
		-e "base_dir=$$(pwd)" --become \
		playbooks/install-rsyslog.yml --limit vlt
	@ANSIBLE_HOST_KEY_CHECKING=False ansible-playbook -i inventory/ \
		-e "base_dir=$$(pwd)" --become \
		playbooks/install-bird.yml --limit vlt
	@ANSIBLE_HOST_KEY_CHECKING=False ansible-playbook -i inventory/ \
		-e "base_dir=$$(pwd)" --become \
		playbooks/install-vlt-network.yml --limit vlt

.PHONY: vlt-config
vlt-config: render-config
	@echo "==> Syncing VLT configurations (BIRD, Docker containers)..."
	@$(MAKE) sync-bird
	@$(MAKE) apply

.PHONY: vlt
vlt: render-terraform vlt-infrastructure vlt-setup vlt-config
	@echo ""
	@echo "==> VLT server provisioning complete!"
	@echo ""
	@terraform -chdir=./terraform output vlt_servers

.PHONY: vlt-status
vlt-status:
	@echo "==> VLT agent status overview..."
	@ansible-playbook -i inventory/ --become playbooks/vlt-status.yml

.PHONY: docker-maintenance
docker-maintenance:
	@echo "==> Installing Docker log rotation + weekly image prune on all hosts..."
	@ansible-playbook -i inventory/ playbooks/install-docker-maintenance.yml

.PHONY: backup-postgres
backup-postgres:
	@echo "==> Dumping all PostgreSQL databases from coreams01..."
	@mkdir -p backups/postgres
	@stamp=$$(date -u +%Y%m%dT%H%M%SZ); \
	out="backups/postgres/postgresql-$$stamp.sql.gz"; \
	ssh -o ConnectTimeout=15 nxthdr@ams01.core.infra.nxthdr.dev \
		'docker exec postgresql sh -c "pg_dumpall -U \$$POSTGRES_USER --clean --if-exists" | gzip -9' > "$$out"; \
	if ! gzip -t "$$out" 2>/dev/null; then \
		echo "FAILED: $$out is not a valid gzip stream (dump aborted?)"; rm -f "$$out"; exit 1; \
	fi; \
	dbs=$$(gzip -dc "$$out" | grep -c '^CREATE DATABASE'); \
	roles=$$(gzip -dc "$$out" | grep -c '^CREATE ROLE'); \
	if [ "$$dbs" -lt 4 ]; then \
		echo "FAILED: expected >=4 databases in the dump, found $$dbs"; rm -f "$$out"; exit 1; \
	fi; \
	echo "    $$out"; \
	echo "    $$(du -h "$$out" | cut -f1)  |  $$dbs databases, $$roles roles"; \
	gzip -dc "$$out" | grep '^CREATE DATABASE' | sed -E 's/CREATE DATABASE ([a-z_]+).*/      - \1/'; \
	echo ""; \
	echo "==> Pruning dumps older than the most recent 14..."; \
	ls -1t backups/postgres/postgresql-*.sql.gz 2>/dev/null | tail -n +15 | while read old; do \
		echo "    removed $$old"; rm -f "$$old"; \
	done; \
	echo "==> Done. $$(ls -1 backups/postgres/postgresql-*.sql.gz 2>/dev/null | wc -l | tr -d ' ') dump(s) retained."

.PHONY: vlt-prune
vlt-prune:
	@echo "==> Pruning VLT servers removed from inventory..."
	@echo ""
	@inventory_hosts=$$(grep -E '^[[:space:]]+vlt[a-z]+[0-9]+:$$' inventory/inventory.yml | sed 's/[: ]//g'); \
	state_hosts=$$(terraform -chdir=./terraform state list 2>/dev/null \
		| grep 'module\.vlt_server\[' \
		| sed 's/.*\["\(.*\)"\].*/\1/' \
		| sort -u); \
	to_remove=""; \
	for host in $$state_hosts; do \
		if ! echo "$$inventory_hosts" | grep -qx "$$host"; then \
			to_remove="$$to_remove $$host"; \
		fi; \
	done; \
	if [ -z "$$to_remove" ]; then \
		echo "Nothing to prune — all state entries match inventory."; \
		exit 0; \
	fi; \
	echo "Servers to remove:$$to_remove"; \
	echo ""; \
	read -p "Proceed? (y/N) " confirm; \
	if [ "$$confirm" != "y" ] && [ "$$confirm" != "Y" ]; then \
		echo "Aborted."; \
		exit 0; \
	fi; \
	echo ""; \
	for host in $$to_remove; do \
		echo "Removing Docker state for $$host..."; \
		terraform -chdir=./terraform state rm "module.vlt_$${host}" 2>/dev/null || true; \
	done; \
	echo ""; \
	echo "Rendering Terraform from inventory..."; \
	$(MAKE) render-terraform; \
	echo ""; \
	echo "Re-initializing Terraform..."; \
	terraform -chdir=./terraform init; \
	echo ""; \
	echo "Destroying Vultr servers for:$$to_remove"; \
	terraform -chdir=./terraform apply -auto-approve; \
	echo ""; \
	echo "==> Pruning complete. Removed:$$to_remove"

# IXP Server Automation
.PHONY: ixp-setup
ixp-setup: render-config
	@echo "==> Running IXP server setup playbooks..."
	@echo "Note: Server must already exist and be accessible via SSH."
	@echo "Note: You will be prompted for the root password."
	@echo ""
	@ANSIBLE_HOST_KEY_CHECKING=False ansible-playbook -k -i inventory/ \
		-e "base_dir=$$(pwd)" -e @secrets/secrets.yml -e 'ansible_user=root' \
		--vault-password-file .password \
		playbooks/install-user.yml --limit ixp
	@echo ""
	@echo "==> User created. Running remaining setup as nxthdr user..."
	@ANSIBLE_HOST_KEY_CHECKING=False ansible-playbook -i inventory/ \
		-e "base_dir=$$(pwd)" --ask-become-pass \
		playbooks/install-docker.yml --limit ixp
	@ANSIBLE_HOST_KEY_CHECKING=False ansible-playbook -i inventory/ \
		-e "base_dir=$$(pwd)" --become \
		playbooks/install-hsflowd.yml --limit ixp
	@ANSIBLE_HOST_KEY_CHECKING=False ansible-playbook -i inventory/ \
		-e "base_dir=$$(pwd)" --become \
		playbooks/install-rsyslog.yml --limit ixp
	@ANSIBLE_HOST_KEY_CHECKING=False ansible-playbook -i inventory/ \
		-e "base_dir=$$(pwd)" --become \
		playbooks/install-bird.yml --limit ixp
	@ANSIBLE_HOST_KEY_CHECKING=False ansible-playbook -i inventory/ \
		-e "base_dir=$$(pwd)" --become \
		playbooks/install-wireguard.yml --limit ixp

.PHONY: ixp-config
ixp-config: render-config
	@echo "==> Syncing IXP configurations (BIRD, WireGuard, Docker containers)..."
	@$(MAKE) sync-bird
	@$(MAKE) sync-wireguard
	@$(MAKE) apply

.PHONY: ixp
ixp: ixp-setup ixp-config
	@echo ""
	@echo "==> IXP server setup complete!"

# Core Server Automation
.PHONY: core-setup
core-setup: render-config
	@echo "==> Running Core server setup playbooks..."
	@echo "Note: Server must already exist and be accessible via SSH."
	@echo "Note: You will be prompted for the root password."
	@echo ""
	@ANSIBLE_HOST_KEY_CHECKING=False ansible-playbook -k -i inventory/ \
		-e "base_dir=$$(pwd)" -e @secrets/secrets.yml -e 'ansible_user=root' \
		--vault-password-file .password \
		playbooks/install-user.yml --limit core
	@echo ""
	@echo "==> User created. Running remaining setup as nxthdr user..."
	@ANSIBLE_HOST_KEY_CHECKING=False ansible-playbook -i inventory/ \
		-e "base_dir=$$(pwd)" --ask-become-pass \
		playbooks/install-docker.yml --limit core
	@ANSIBLE_HOST_KEY_CHECKING=False ansible-playbook -i inventory/ \
		-e "base_dir=$$(pwd)" --become \
		playbooks/install-hsflowd.yml --limit core
	@ANSIBLE_HOST_KEY_CHECKING=False ansible-playbook -i inventory/ \
		-e "base_dir=$$(pwd)" --become \
		playbooks/install-rsyslog.yml --limit core
	@ANSIBLE_HOST_KEY_CHECKING=False ansible-playbook -i inventory/ \
		-e "base_dir=$$(pwd)" --become \
		playbooks/install-bird.yml --limit core
	@ANSIBLE_HOST_KEY_CHECKING=False ansible-playbook -i inventory/ \
		-e "base_dir=$$(pwd)" --become \
		playbooks/install-wireguard.yml --limit core

.PHONY: core-config
core-config: render-config
	@echo "==> Syncing Core configurations (BIRD, WireGuard, Docker containers)..."
	@$(MAKE) sync-bird
	@$(MAKE) sync-wireguard
	@$(MAKE) apply

.PHONY: core
core: core-setup core-config
	@echo ""
	@echo "==> Core server setup complete!"
