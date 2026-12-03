# 용어집

| 용어 | 뜻 |
|---|---|
| **OAuth** | 구글·라인·카카오 같은 외부 계정으로 로그인하게 해주는 표준 방식. |
| **Client ID** | 우리 앱을 provider가 식별하는 **공개** 식별자. 노출돼도 비교적 안전하지만 관리 대상. |
| **Client Secret** | 우리 앱임을 증명하는 **비밀** 값. 절대 노출 금지(커밋·채팅·티켓 X). |
| **REST API 키** (Kakao) | 카카오에서 Client ID 역할을 하는 값. (JavaScript 키·Admin 키와 **다름** — REST API 키를 써야 함) |
| **Channel ID / Channel Secret** (LINE) | 라인에서 Client ID / Client Secret에 해당. |
| **리다이렉트/콜백 URL** | 로그인 후 provider가 사용자를 되돌려보낼 우리 앱 주소. provider 콘솔에 정확히 등록해야 함 → [규칙](concepts/redirect-urls.md). |
| **동의항목(Consent)** | 로그인 시 사용자에게 어떤 정보(닉네임·이메일 등)를 받을지 provider 콘솔에서 켜는 설정. |
| **Webhook(웹훅)** | provider가 사건(결제 완료 등)을 우리 서버로 알려주는 콜백. |
| **Publishable key / Secret key** (Stripe) | 각각 프런트 공개용 / 서버 비밀용 결제 키. |
| **환경(dev/rc/prod)** | 개발 / 검수 / 실사용 단계. 자격증명은 환경마다 따로 → [환경 개념](concepts/environments.md). |
| **NEXTAUTH_URL** | 앱의 정규 주소. 배포 시 자동 주입되며 콜백 URL 생성 기준이 됨. |
| **VPN 전용** | dev·rc는 사내 VPN 안에서만 접속 가능. |
| **어드민 프로젝트** | 다른 프로젝트(부모)의 데이터를 관리하는 별도 앱. 자기 DB + 부모 DB에 동시에 연결되며 rc까지만 배포 → [어드민 프로젝트](guides/admin-project.md). |
| **부모(원본) 프로젝트** | 어드민이 관리하는 대상 프로젝트. 데이터·스키마의 주인은 언제나 부모. |
| **DB 참조 대상** | 프로젝트 설정에서 부모를 지정하는 항목. 값이 있으면 그 프로젝트는 어드민이 됨. |
| **`SOURCE_DB_*`** | 어드민 앱에 주입되는 **부모 DB** 접속 정보. 자기 DB는 `DB_*`. |
