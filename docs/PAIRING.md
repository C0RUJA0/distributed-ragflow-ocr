# Pairing a node without granting a server shell

The server has a dedicated `ocr-node` account. It has no sudo rights and uses `/usr/sbin/nologin` as its shell. Its token file is `/home/ocr-node/server-token`, readable only by that account. The coordinator itself remains bound to `127.0.0.1:18765`.

On the first run, `node.py` creates an Ed25519 key and prints its **public** half. The server administrator adds one line per node to `/home/ocr-node/.ssh/authorized_keys`:

```text
restrict,port-forwarding,permitopen="127.0.0.1:18765",command="internal-sftp" ssh-ed25519 PUBLIC_KEY_HERE node-name
```

Use owner `ocr-node` and mode `700` for `.ssh`, and owner `ocr-node` and mode `600` for `authorized_keys` and `server-token`. The key options permit only SFTP for token retrieval and a local SSH tunnel to the coordinator. They do not permit a shell, a TTY, agent forwarding, or forwarding to other ports. The node needs no inbound port and no known LAN IP.

After the public key is added, rerun the same `node.py` file on the PC. Keep its private key and token local; never paste either one into chat, issues, or the public repository.
