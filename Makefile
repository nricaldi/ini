STAGING_SSH ?= ini-staging

.PHONY: staging-deploy staging-status staging-logs

staging-deploy:
	bash deploy/preview/deploy-native.sh "$(STAGING_SSH)"

staging-status:
	ssh -- "$(STAGING_SSH)" 'cat "$$HOME/ini-staging/revision" && systemctl --user status ini-staging.service --no-pager'

staging-logs:
	ssh -- "$(STAGING_SSH)" 'journalctl --user -u ini-staging.service -n 50 --no-pager'
