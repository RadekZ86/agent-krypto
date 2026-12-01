import paramiko

ssh = paramiko.SSHClient()
ssh.load_system_host_keys()
ssh.set_missing_host_key_policy(paramiko.RejectPolicy())
ssh.connect("s84.mydevil.net", port=22, username="MagicParty")

# Check logs
stdin, stdout, stderr = ssh.exec_command("tail -80 /tmp/uvicorn.log")
print(stdout.read().decode())

ssh.close()
