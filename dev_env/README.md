# SRE Pilot 开发命令

打开 Anaconda PowerShell Prompt。已有同名 Python 3.11 环境时跳过对应的 create。

## 1. 后端

~~~powershell
Set-Location 'D:\SRE Pilot\env'
conda create -n sre-pilot python=3.11 pip -y
conda activate sre-pilot
python -m pip install -r requirements.txt
python -m pip check
~~~

## 2. 本地嵌入与重排，共用一份 GPU PyTorch

~~~powershell
conda create -n sre-rag python=3.11 pip -y
conda activate sre-rag
python -m pip install -r requirements-rag.txt
python -m pip check
python -c "import torch; assert torch.cuda.is_available(); print(torch.__version__,torch.cuda.get_device_name(0),torch.ones(1,device='cuda:0'))"
~~~

## 3. Docker Desktop 一个分组，三个独立服务

展开 sre-pilot 可以分别查看 postgres（5432）、milvus（19530）和 attu（3000） 的日志、端口与资源。点父组一次即可一起启停。Compose 使用三个官方镜像，不使用旧版单容器 Dockerfile。

首次从旧 db 服务切换时，先拉取镜像。成功后停止并移除旧容器，保留原有的 sre-pilot_pgdata 和 sre-pilot_milvusdata 两个命名卷。已有数据库沿用原密码。不要使用 -v 删除卷。

~~~powershell
Set-Location 'D:\SRE Pilot\env'
docker compose pull
docker stop -t 90 sre-pilot-db
docker rm sre-pilot-db
docker compose up -d --wait --wait-timeout 240
~~~

新安装或日常启动只需在 env 目录运行 docker compose up -d。

## 4. 检查状态与分别查看日志

~~~powershell
docker compose ps
docker compose exec postgres psql -U sre_pilot -d sre_pilot -c "SELECT current_database();"
docker compose exec milvus curl -fsS http://127.0.0.1:9091/healthz
Start-Process 'http://127.0.0.1:3000'
docker compose logs --tail 30 postgres
docker compose logs --tail 30 milvus
~~~

Attu 连接地址填写 milvus:19530。9091 只在 Milvus 容器内提供健康检查。

## 5. 一次停止三个服务

~~~powershell
docker compose stop
~~~

