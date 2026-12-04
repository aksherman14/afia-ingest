# Deploying afia-ingest

1. Create a server: Ubuntu 22.04/24.04, 2 vCPU, 4 GB RAM, 80 GB disk (any provider; ~$20-25/month).
2. Copy and run:
   ```
   scp afia-ingest.zip root@SERVER:~
   ssh root@SERVER 'apt-get install -y unzip && unzip -o afia-ingest.zip && cd afia-ingest && bash deploy/install.sh'
   ```
   Paste API keys when asked, or press Enter to skip (add later in `.env`, then `docker compose up -d`).
3. Check: `docker compose exec worker python -m afia_ingest status`.

Scanner access: the database port is private. To let the scanner read it from another machine, add
`ports: ["127.0.0.1:5432:5432"]` under `db` in docker-compose.yml and use an SSH tunnel or a private
network; log in as `scanner_ro`.

Updating: copy the new zip, unzip over the folder, `docker compose up -d --build && docker compose exec worker python -m afia_ingest migrate`.
