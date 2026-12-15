# Remote index workers

A remote worker is another computer that rebuilds a search index for your server. It helps when a full rebuild would take long on the server, for example after a tokenizer change on a Raspberry Pi. The feature is optional. Without a worker nothing changes.

## How it works

1. An administrator adds a worker under **Admin → Remote workers** and gets a token.
2. The worker program runs on the other computer and reports to the server while that computer is on. The admin panel shows it as online.
3. The administrator selects an index and **Rebuild on worker**. If no worker is online, the job waits until one reports in.
4. The worker downloads the PDFs of that index, extracts the text on all CPU cores, builds the index and uploads it.
5. The server checks the result, adds or removes the documents that changed in the meantime, and switches to the new index.

The current index stays searchable until the switch, and uploads continue to work. The switch is one atomic step, so a search sees either the old or the new index.

The worker only opens connections **to** the server. It needs no open port, and the server never connects to it.

## Connect the worker

The worker must reach the server's API, the same address your browser uses for it. This is the backend port, `5050` by default, not the frontend. Use whatever connection you already have:

| Connection | Server URL for the worker |
| --- | --- |
| Tailscale Serve | `https://<server>.<tailnet>.ts.net:5050` |
| VPN such as WireGuard, or your LAN | The address of a reverse proxy that forwards to the backend port |
| Public reverse proxy | `https://pdfsearch-api.example.com` |
| Same Linux computer, for a test | `http://127.0.0.1:5050`, with `--network host` added to the `docker run` command |

Use HTTPS on every network you do not fully trust: the token and your PDFs travel over this connection. The published Compose ports listen on the server's loopback interface only, so a LAN or VPN needs a reverse proxy on the server. If the proxy should offer only the worker functions, forward just the path `/worker/`. If it uses a certificate from a private CA, mount the CA file into the worker and set `PDFSEARCH_WORKER_CA_BUNDLE` to its path.

A reverse proxy must allow large request bodies on `/worker/`, because the finished index is uploaded in one request. For nginx, set `client_max_body_size 0` and `proxy_request_buffering off` there.

## Start the worker

Adding a worker shows the complete `docker run` command. It uses the backend image of your server's version:

```sh
docker run -d --name pdfsearch-worker --restart unless-stopped \
  -v pdfsearch-worker:/data \
  -e PDFSEARCH_SERVER_URL=https://pdfsearch.example.com:5050 \
  -e PDFSEARCH_WORKER_TOKEN=<token> \
  ghcr.io/ktv02/pdf-searchengine-backend:<tag of the server> \
  python remote_worker.py --cache-dir /data/cache
```

With `--restart unless-stopped`, the worker is available whenever the computer and Docker are running. For a one-time rebuild, leave that option out and remove the container afterwards with `docker rm -f pdfsearch-worker` and `docker volume rm pdfsearch-worker`.

If the container uses the host's Tailscale connection but cannot resolve the `ts.net` name, add `--network host` on Linux, or use the server's Tailscale IP address with an HTTP reverse proxy.

| Variable | Meaning |
| --- | --- |
| `PDFSEARCH_SERVER_URL` | Address of the server's API |
| `PDFSEARCH_WORKER_TOKEN` | Token from the admin panel |
| `PDFSEARCH_WORKER_TOKEN_FILE` | File with the token, instead of the variable above. It keeps the token out of `docker inspect` |
| `PDFSEARCH_WORKER_PROCESSES` | Number of text extraction processes. Default: all CPU cores |
| `PDFSEARCH_WORKER_CACHE` | Folder for downloaded PDFs, same as `--cache-dir` |
| `PDFSEARCH_WORKER_CA_BUNDLE` | CA file for a server with a private certificate |

Use one token per computer. Two programs with the same token would take the job away from each other.

## Good to know

- **Versions.** Worker and server must agree on the index format. The server refuses a worker that does not fit and the worker's log says so. Update the worker together with the server before rebuilding. Reuse its `/data` volume and cache directory so it can keep the downloaded PDFs, including when upgrading to format 3. See [search formats and rollback](search.md#rebuild-and-rollback).
- **Interruptions.** Short connection losses and server restarts do not matter. If the worker restarts or is silent for 15 minutes, the job goes back to the queue and starts again later. Downloaded PDFs are cached, so the second attempt is faster. After five attempts the job fails and the index stays as it was.
- **Server updates.** A job that waits or runs on a worker does not count as a running document job, so it does not block an automatic deploy.
- **GPU.** The panel lists a worker's GPU for information. Text extraction and indexing use only the CPU.
- **Cloud documents.** Only PDFs stored on the server are sent to the worker. For an index that also has a cloud folder, the new index keeps the cloud documents of the current one, and an ordinary cloud sync starts after the switch. Indexes with cloud documents only cannot be rebuilt remotely.
- **Unreadable files.** The server tries the files that the worker could not read itself. If that fails too, the document of the current index is kept. The finished task lists these files.
- **Changed settings.** A job ends without a change if its index becomes cloud-only, if its worker is removed, or if the server cannot find the PDF folder any more.
- **Previous index.** The index before the last remote rebuild stays in `.remote-workers/previous/<index>` under the index storage root. A later rebuild of the same index replaces that backup.
- **Disk space.** During a rebuild the server needs free space for about two more copies of the index.

## Security

- A token allows its worker to see the PDFs of the job it is working on, as they were when the job was started, and to replace that index, nothing else. The server stores only a hash of it. **Remove** in the admin panel revokes it at once, and a result of this worker that is not installed yet is discarded.
- Only administrators can add workers and start rebuilds.
- The server does not trust the uploaded files. It accepts only plain index files, loads only known index data types from them, and checks that every document has the title and path of a PDF in the job. The document **text** comes from the worker, so only use computers you trust.
- The worker's cache contains the PDFs of every index it has rebuilt, as of the last job of that index, until you delete the volume. Use an encrypted disk on that computer, or remove the volume after the rebuild.
