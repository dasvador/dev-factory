# Java → Next.js 이관 보충

공통 지침(`nextjs_migration_guide.md`)에 더해, 자바 원본에서 자주 걸리는 것들만 짚는다.

## 먼저 영속성 방식부터 판별한다 — JPA와 MyBatis는 접근이 반대다

`pom.xml`/`build.gradle`과 `src/main/resources`를 보고 어느 쪽인지 정한다.

| | JPA (`spring-boot-starter-data-jpa`) | MyBatis (`mybatis-spring-boot-starter`, `**/*Mapper.xml`, `@Mapper`) |
|---|---|---|
| **스키마** | `@Entity`/`@Column`에 **선언적으로 있다** → DDL로 기계 변환 | **저장소에 없을 수 있다**(별도 DDL 관리) → Mapper SQL·도메인 클래스에서 **역산** |
| **쿼리** | 메서드명 규약뿐 → **SQL을 새로 지어야 한다** | Mapper에 **완성된 SQL이 있다** → 거의 그대로 이식 |
| **주된 위험** | 메서드명이 뜻하는 조건을 잘못 옮김 | 동적 SQL의 **조건 분기 누락** |

두 방식이 한 저장소에 섞여 있으면(JPA 엔티티 + 일부 Mapper) 각각 위 규칙을 적용한다.

## JPA인 경우

- **엔티티 → `ensureSchema()` DDL**: `@Table(name=...)`, `@Column(name=...)`을 그대로 쓰고,
  `name` 미지정 필드는 **카멜 → 스네이크**로 변환한다(`totalCopies` → `total_copies`).
  `nullable=false` → `NOT NULL`, `unique=true` → `UNIQUE`, `length=20` → `VARCHAR(20)`,
  `@GeneratedValue(IDENTITY)` → `AUTO_INCREMENT`.
- **메서드명 규약을 SQL로 번역할 때 조건을 빠뜨리지 않는다.**
  `findByBookIdAndReturnedDateIsNull(bookId)` → `WHERE book_id = ? AND returned_date IS NULL`.
  `countBy...` 는 `SELECT COUNT(*)`. **`IsNull`/`IsNotNull`/`Between`/`OrderBy` 접미사를 모두 반영한다** —
  이름이 길수록 조건이 많고, 하나라도 빠지면 대출 한도·연체 판정 같은 규칙이 조용히 틀어진다.

## MyBatis인 경우

- **SQL은 새로 짓지 말고 옮긴다.** `<select>`/`<insert>`/`<update>` 본문이 이미 정답이다.
  `#{param}` → 파라미터 바인딩(`?`)으로 바꾸고, `<include refid="...">`는 해당 `<sql>` 조각을
  펼쳐 넣는다. MySQL 방언이면 함수(`NOW()`, `CONCAT`)는 그대로 쓴다.
- **동적 SQL의 분기를 전부 옮긴다.** `<where>` + `<if>` 조합은 조건이 **선택적**이라는 뜻이다.
  각 `<if test="...">`를 그대로 조건부 `AND` 절로 재현한다. 예:

  ```
  <where>
    <if test="keyword != null and keyword != ''">
      AND (sku LIKE CONCAT('%', #{keyword}, '%') OR name LIKE CONCAT('%', #{keyword}, '%'))
    </if>
    <if test="lowStockOnly"> AND quantity &lt; #{lowThreshold} </if>
  </where>
  ```
  → 파라미터가 있을 때만 절과 바인딩을 함께 추가한다. **빈 문자열도 "조건 없음"으로 취급**해야
  원본과 결과가 같다(`keyword=''`가 전체 조회인지 빈 결과인지가 달라진다).
  `<foreach>`는 `IN (?, ?, ...)`로 펼치되 **목록이 비었을 때의 동작**을 원본과 맞춘다.
- **`ORDER BY`를 빠뜨리지 않는다** (`ORDER BY name ASC, id ASC` 같은 2차 정렬까지).
- **스키마가 저장소에 없으면 역산한다**: Mapper의 컬럼 목록·`INSERT` 컬럼·도메인 클래스 필드
  타입에서 `CREATE TABLE`을 만든다. `<sql id="...Columns">` 조각이 사실상 컬럼 목록이다.
  `created_at`/`updated_at`처럼 SQL에만 등장하고 도메인 클래스에 없는 컬럼을 놓치지 말 것.

## 조건부 UPDATE로 지키던 동시성을 SELECT-후-UPDATE로 바꾸지 않는다

MyBatis/JPA 양쪽 모두, **`WHERE`에 조건을 얹은 단일 UPDATE**는 경합을 막으려는 의도적 설계다.

```
UPDATE items SET quantity = quantity + #{delta}
WHERE id = #{id} AND quantity + #{delta} >= 0
```

이건 "갱신된 행 수가 0이면 재고 부족"이라는 판정까지 포함한다. 먼저 `SELECT`로 확인한 뒤
`UPDATE`하는 형태로 바꾸면 **동시 출고에서 재고가 음수가 된다.** 원본의 단일 문장 구조와
`affectedRows === 0` 분기를 그대로 유지한다. JPA의 `@Version`(낙관적 락)이나
`@Lock(PESSIMISTIC_WRITE)`도 마찬가지로 대응 수단(`SELECT ... FOR UPDATE`)을 유지한다.

## 공통

- **`@Transactional` 경계를 유지한다.** 여러 문장이 한 트랜잭션이었다면 이관 후에도 하나여야 한다.
- **예외 → 상태코드 매핑을 옮긴다.** `@RestControllerAdvice`/`@ExceptionHandler`가 예외 타입별로
  400/404/409를 내고 있다. 전부 500으로 뭉개지 말고 **에러 메시지 문구까지 원문 그대로** 유지한다.
- **검증 애노테이션도 규칙이다.** `@NotBlank`/`@Size`/`@Min`은 API 라우트의 입력 검증으로 옮기고,
  위반 시 원본과 같은 상태코드·메시지를 낸다.
- `src/main/resources/static/*.html`은 App Router 페이지로 재구현한다.
- `server.port` 설정은 옮기지 않는다 — 배포는 3000 고정 계약이다.

## 삭제 시 유의

`target/`, `build/`, `*.class`는 보통 `.gitignore` 대상이라 저장소에 없다.
`.gitignore` 자체는 **Next.js용으로 갱신**한다(`node_modules/`, `.next/` 추가).
