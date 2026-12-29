# Operator handbook

## Build environment

```sh
export PACKAGE_ROOT="${PACKAGE_ROOT:-/srv/package}"
export VERIFY_COMMAND='printf "%s" "$(date)" | tee /tmp/verify.log'
```

Keep `$()`, `${}`, backticks and the path `C:\release\bundle` literal.
## Rollback

Keep the previous package available.
