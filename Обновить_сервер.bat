@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "SCP=C:\Program Files\Git\usr\bin\scp.exe"
set "SSH=C:\Program Files\Git\usr\bin\ssh.exe"
set "VPS=root@89.22.228.22"
set "SSH_KEY=%~dp0.ssh\id_ed25519"
set "KNOWN_HOSTS=%~dp0.ssh\known_hosts"
set "REMOTE_STAGE=/root/forest-fair-deploy-staging"

echo [1/4] Checking required files...
for %%F in (bot.py consultant_format.py ok_api.py ok_bot.py ok_consultant.py consultant_core.py vk_auth.py auth_api.py auth_store.py auth_email.py email_auth_api.py email_smtp.py telegram_auth.py telegram_oidc.py auth_schema.sql cart.py order_catalog.json deploy_remote.sh) do (
    if not exist "%%F" (
        echo ERROR: Missing local file %%F
        goto :fail
    )
)
if not exist "%SCP%" goto :fail
if not exist "%SSH%" goto :fail
if not exist "%SSH_KEY%" goto :fail
if not exist "%KNOWN_HOSTS%" goto :fail

echo [2/4] Preparing remote staging directory...
"%SSH%" -i "%SSH_KEY%" -o UserKnownHostsFile="%KNOWN_HOSTS%" -o StrictHostKeyChecking=yes -p 22 %VPS% "mkdir -p /root/forest-fair-deploy-staging && chmod 700 /root/forest-fair-deploy-staging"
if errorlevel 1 goto :fail

echo [3/4] Uploading backend files and deployment script to staging...
"%SCP%" -i "%SSH_KEY%" -o UserKnownHostsFile="%KNOWN_HOSTS%" -o StrictHostKeyChecking=yes -P 22 bot.py consultant_format.py ok_api.py ok_bot.py ok_consultant.py consultant_core.py vk_auth.py auth_api.py auth_store.py auth_email.py email_auth_api.py email_smtp.py telegram_auth.py telegram_oidc.py auth_schema.sql cart.py order_catalog.json deploy_remote.sh %VPS%:%REMOTE_STAGE%/
if errorlevel 1 goto :fail

echo [4/4] Running remote deployment with backup, health check and rollback...
"%SSH%" -i "%SSH_KEY%" -o UserKnownHostsFile="%KNOWN_HOSTS%" -o StrictHostKeyChecking=yes -p 22 %VPS% "chmod 700 /root/forest-fair-deploy-staging/deploy_remote.sh && /root/forest-fair-deploy-staging/deploy_remote.sh"
if errorlevel 1 goto :fail

echo.
echo SUCCESS: Backend installed; service and HTTP API passed checks.
echo Website deployment remains separate.
goto :end

:fail
echo.
echo ERROR: Update stopped. Check the message above.
echo No further deployment steps will be attempted.

:end
pause
