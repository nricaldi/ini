NANODE_SSH ?= ini-nanode

.PHONY: test staging-status prod-status staging-logs prod-logs

test:
	docker compose run --rm web python -Wa manage.py test

staging-status:
	ssh -- "$(NANODE_SSH)" 'cat /srv/ini/staging/current/metadata && docker ps --filter label=com.docker.compose.project=ini-staging'

prod-status:
	ssh -- "$(NANODE_SSH)" 'cat /srv/ini/prod/current/metadata && docker ps --filter label=com.docker.compose.project=ini-prod'

staging-logs:
	ssh -- "$(NANODE_SSH)" 'cid=$$(docker ps -q --filter label=com.docker.compose.project=ini-staging --filter label=com.docker.compose.service=web | head -n 1); test -n "$$cid" && docker logs --tail=50 "$$cid"'

prod-logs:
	ssh -- "$(NANODE_SSH)" 'cid=$$(docker ps -q --filter label=com.docker.compose.project=ini-prod --filter label=com.docker.compose.service=web | head -n 1); test -n "$$cid" && docker logs --tail=50 "$$cid"'
