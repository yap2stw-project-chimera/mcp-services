make systemd systems like this.
and hook them all up to home assistant

[Unit]
Description=Aurum open streat map
After=network.target mariadb.service

[Service]
Type=simple
User=sophia
WorkingDirectory=/home/sophia/mcp-servers/mcp_locations/
ExecStart=/home/sophia/.local/bin/mcp-proxy --host 127.0.0.1 --port 7013 /home/sophia/mcp-servers/mcp_locations/server.py
Restart=always
RestartSec=10
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
# mcp-services
# mcp-services
