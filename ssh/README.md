# SSH keys

Place the private key(s) used to reach your cluster nodes here. The directory is
mounted read-only into the container at `/config/ssh`, and everything in it
except this file is gitignored.

```bash
cp ~/.ssh/my_cluster_key ./ssh/cluster_key
chmod 600 ./ssh/cluster_key
```

Then point the config at it:

- `cluster.yaml` → `ssh_defaults.key_path: /config/ssh/cluster_key`
- `.env` → `K8S_DR_SSH_KEY_PATH=/config/ssh/cluster_key`

If you run the server outside Docker, use the real host path instead
(e.g. `~/.ssh/my_cluster_key`) and skip this directory entirely.

**Never commit a private key.** If one was committed by accident, rotate it —
removing the file from history is not enough.
