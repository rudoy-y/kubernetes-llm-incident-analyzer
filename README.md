# Kubernetes LLM Incident Analyzer

Research prototype v1.0.0 — магістерська робота «Інтелектуальна система моніторингу та оптимізації контейнеризованих сервісів у Kubernetes з використанням LLM».

## Призначення

Збір діагностичного контексту Kubernetes та Prometheus за запитом інженера, аналіз через OpenAI API, формування структурованого діагнозу та рекомендацій. Система не змінює ресурси Kubernetes автоматично.

## Архітектура

```mermaid
flowchart TD
    A[FastAPI demo] --> B[Prometheus]
    C[Kubernetes API: Pod, Events, Logs] --> D[Context Builder]
    B --> D
    D --> E[incident-context.json]
    E --> F[LLM Analyzer]
    F --> G[OpenAI API]
    G --> F
    F --> H[diagnosis.json]
    H --> I[SRE engineer]
```

## Середовище

Експериментальний стенд: два AWS EC2, K3s v1.37.2+k3s1, Helm chart kube-prometheus-stack 93.1.1, Python 3.14.4 для Analyzer. Demo використовує python:3.12-slim, FastAPI 0.115.12, Uvicorn 0.34.2, prometheus-client 0.21.1.

Передумови: робочий K3s-кластер, kubectl з доступом до Pod, Events і Logs, Helm, storage class local-path, Python та доступ до PyPI і OpenAI API. Команди нижче виконуються з кореня проєкту, якщо не зазначено інше. Розгортання з нуля цими командами окремо не перевірялося.

## Розгортання

```bash
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo update
helm upgrade --install monitoring prometheus-community/kube-prometheus-stack \
  --version 93.1.1 --namespace monitoring --create-namespace \
  -f monitoring/values.yaml --wait --timeout 10m
kubectl create namespace thesis-demo --dry-run=client -o yaml | kubectl apply -f -
kubectl -n thesis-demo create configmap thesis-demo-code \
  --from-file=app.py=demo-app/app.py --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -f demo-app/deployment.yaml
kubectl rollout status deployment/thesis-demo -n thesis-demo --timeout=360s
```

У окремих терміналах:

```bash
kubectl -n monitoring port-forward svc/monitoring-kube-prometheus-prometheus 9090:9090
```

```bash
kubectl -n thesis-demo port-forward svc/thesis-demo 8000:8000
```

## Запуск Analyzer

```bash
cd analyzer
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m pip check
POD=$(kubectl get pod -n thesis-demo -l app=thesis-demo -o jsonpath='{.items[0].metadata.name}')
python analyzer.py --namespace thesis-demo --pod "$POD" --container demo \
  --minutes 5 --output incident-context.json
read -rsp 'OpenAI API key: ' OPENAI_API_KEY; echo
export OPENAI_API_KEY
python llm_analyzer.py --input incident-context.json --output diagnosis.json
```

`PROMETHEUS_URL` (default http://127.0.0.1:9090), `OPENAI_MODEL` (default gpt-4.1-mini) можна налаштувати через ENV. `--model` перевизначає модель. API оплачується окремо. Не зберігати ключі в репозиторії.

## Діагностичні дані

Pod configuration, conditions, container states, restart count, Events, останні 100 рядків поточних і попередніх логів. Instant та historical metrics: CPU cores, CFS throttled-period ratio, memory working set bytes; historical HTTP request rate, 5xx rate, error percentage, rolling P95 для /work. Історичні метрики агрегуються у min/max/avg/last/samples з кроком 15 секунд. Вікна rate: 1 хв для CPU, 2 хв для HTTP. Відсутні числові дані — null.

Результат LLM: incident_detected, root_cause, confidence (low/medium/high), evidence, recommendations, limitations.

## Експерименти

| ID | Сценарій | Результат |
|---|---|---|
| BASELINE | Нормальний стан | Інцидент не виявлено |
| CPU-01 | Початкова перевірка навантаження | CPU saturation підтверджено, без окремої LLM-оцінки |
| CPU-02 | CPU saturation | Виявлено throttling, неточності інтерпретації |
| CPU-03 | CPU та latency | CPU до 500.49m, throttling 98.86%, rolling P95 max 73.75 → 99.90 ms; latency відновлено після первинної LLM-оцінки |
| MEM-01 | OOMKilled | Правильний механізм, помилка перетворення одиниць пам'яті |
| APP-01 | HTTP 500 | 30 із 100 тестових запитів; помилкова першопричина LLM |
| APP-02 | Prompt v2 | Повторний аналіз контексту APP-01, покращення класифікації |
| READY-01 | Readiness failure | Running / NotReady, HTTP 503, без нових рестартів |
| CRASH-01 | CrashLoopBackOff | Exit 1, 6 рестартів, коректна класифікація |

Окрема перевірка HTTP-метрик: 13 вимірювань, останній error rate 30.137% при цільових 30%. Оригінальні дані зберігаються в experiments/ та validation/. Версії коду змінювалися під час дослідження; фінальний реліз не є версією всіх попередніх тестів.

## Обмеження

- Прототип не є production-ready. Збір контексту запускається вручну; автоматичний Alertmanager webhook і remediation відсутні.
- HTTP-метрики охоплюють лише /work, /fault/error, /fault/slow, /fault/cpu. P95 — оцінка гістограми часу обробника /work, не end-to-end latency. Середнє rolling P95 не є загальним P95.
- CFS throttling ratio — частка періодів із throttling, не частка втраченого CPU time.
- --end-time визначає історичне вікно метрик та фільтр Events, але не відновлює минулий Pod status, instant metrics або логи. Для ретроспективного аналізу використовувати збережені контексти.
- Відсутність метрики не означає нуль. Недоступність Prometheus або Kubernetes API може перервати збір.
- LLM може помилятися у причинності, одиницях вимірювання та рекомендаціях. Confidence не калібрована. Невелика вибірка не дає статистичної оцінки точності.
- Demo встановлює залежності під час старту; образ і транзитивні залежності demo не зафіксовані за digest/lockfile.
- Prometheus retention: 7 днів або 5 GB; локальні PVC не є резервною копією.
- Fault endpoints не автентифіковані. Використовувати лише в ізольованому стенді, не публікувати через Ingress/LoadBalancer. Логи перед передаванням зовнішній LLM необхідно перевіряти на конфіденційні дані.
