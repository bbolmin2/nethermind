# Nethermind 로컬 PoC 환경

공식 이미지 `nethermind/nethermind:2.3.0`(2026-12-29 기준 `latest`) 노드 2개를 P2P로 연결한 로컬 체인입니다. 합의 클라이언트 대신 `poc.py`가 Engine API로 블록을 만들고 가져오게 합니다. Linux에서 확인했습니다.

## 준비

Docker(Compose v2 포함)와 Python 3가 필요합니다.

```bash
cd poc
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python poc.py up
python poc.py smoke
```

## 명령

| 명령 | 동작 |
|---|---|
| `up` | 현재 메인넷 규칙(Osaka + BPO2)으로 새 체인을 시작합니다. 이전 체인은 지웁니다. |
| `up --fork amsterdam` | 제네시스부터 Amsterdam 규칙을 적용합니다. |
| `up --fork transition --fork-in 60` | BPO2로 시작해 60초 뒤 Amsterdam으로 넘어갑니다. |
| `mine 3` | 블록 3개를 만들어 두 노드에서 각각 실행하고 검증합니다. |
| `mine 3 --only-a` | 노드 A에만 블록을 넣습니다. |
| `status`, `accounts`, `down` | 상태, 자금이 있는 테스트 계정, 종료 및 삭제 |

`NM_IMAGE`로 다른 이미지를, `NM_LOG=trace`로 로그 수준을, `NM_MEM`으로 메모리 한도(기본 4g)를 바꿉니다.

| 노드 | JSON-RPC | Engine API | P2P |
|---|---|---|---|
| A | 127.0.0.1:18545 | 127.0.0.1:18551 | 127.0.0.1:13030 |
| B | 127.0.0.1:28545 | 127.0.0.1:28551 | 127.0.0.1:23030 |

로그는 `docker logs nmpoc-node-a-1`로 봅니다. 노드 키는 고정이라 enode가 바뀌지 않습니다.

## PoC 작성

```python
import poc
tx = poc.send(to="0x...", data="0x...", gas=1_000_000)   # 노드 A에 제출
b = poc.build()                                          # 노드 A가 만든 페이로드
b["payload"]["gasUsed"] = "0x1"                          # 필요하면 변조
print(poc.new_payload(b, "b"))                           # 노드 B의 검증 결과
```

페이로드를 변조하면 `blockHash`도 다시 계산해야 합니다. 그대로 두면 해시 불일치에서 거부되어 그 뒤의 검증 코드에 닿지 않습니다.

## 소스와 이미지 맞추기

이미지는 커밋 `8b187c8ce01590ea60cfae0aa6cc0665bb70c74e`로 빌드되었습니다. 오디팅은 `master`가 아니라 이 커밋을 기준으로 합니다.

```bash
git fetch origin 8b187c8ce01590ea60cfae0aa6cc0665bb70c74e
git worktree add --detach ../nethermind-2.3.0 8b187c8ce01590ea60cfae0aa6cc0665bb70c74e
cd ../nethermind-2.3.0
docker run --rm -e NuGetAudit=false -v "$PWD:/src" -w /src/src/Nethermind \
  mcr.microsoft.com/dotnet/sdk:11.0.100-resolute \
  dotnet test --project Nethermind.Evm.Test/Nethermind.Evm.Test.csproj -c release -- --filter FullyQualifiedName~Eip7702
```

`NuGetAudit=false`가 없으면 `Microsoft.Bcl.Cryptography` 10.0.2 보안 권고(GHSA-jhxf-6qff-p2jg) 때문에 빌드가 멈춥니다.

## 메인넷과 다른 점

- 체인 ID는 1337이고, 모든 포크가 제네시스부터 활성화됩니다. 메인넷 상태와 과거 블록은 없습니다.
- 2.3.0의 메인넷 설정에는 Amsterdam 활성화 시각이 없습니다. Amsterdam 규칙은 이 환경의 제네시스가 켭니다.
- Amsterdam 시스템 컨트랙트는 제네시스에 미리 배포합니다. EIP-8282 바이트코드는 2.3.0의 테스트 상수에서 가져왔습니다.
- 두 노드는 `SnapSync`와 `FastSync`를 끄고 전체 동기화를 합니다. 디스커버리도 꺼져 있습니다.
- Docker 네트워크에 NAT가 없어 노드가 인터넷으로 나가지 못합니다.

## 주의

- 시험은 이 로컬 체인에서만 합니다. 바운티 규칙은 메인넷과 공개 테스트넷에서의 시험을 허용하지 않습니다.
- 발견한 취약점의 PoC를 공개 저장소에 푸시하지 않습니다.
