# Recipes for scripts/check_make_strict.sh, read after the Makefile. Each must fail before "reached".
probe-errexit:
	@false; echo reached
probe-pipefail:
	@false | true; echo reached
probe-nounset:
	@echo "$$fabguard_unset_probe"; echo reached
