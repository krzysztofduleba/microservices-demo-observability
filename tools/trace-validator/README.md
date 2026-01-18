# Trace Validator

Narzędzie do walidacji propagacji kontekstu tracingowego między serwisami w architekturze mikrousługowej.

## Funkcjonalności

- Sprawdza spójność `trace_id` między serwisami
- Waliduje relacje parent-child między spanami
- Wykrywa brakujące serwisy w trace'ach
- Buduje macierz propagacji (który serwis wywołuje który)
- Generuje raporty w formacie tekstowym lub JSON

## Wymagania

- Python 3.12+
- Dostęp do backendu tracingowego (Tempo/Jaeger)

## Lokalne uruchomienie

```bash
# Instalacja zależności
pip install -r requirements.txt

# Uruchomienie z Tempo
python trace_validator.py \
  --backend-url http://localhost:3100 \
  --backend-type tempo \
  --limit 50 \
  --verbose

# Uruchomienie z Jaeger
python trace_validator.py \
  --backend-url http://localhost:16686 \
  --backend-type jaeger \
  --limit 50 \
  --verbose

# Tryb ciągły (monitoring)
python trace_validator.py --continuous --interval 60
```

## Wdrożenie na Kubernetes

### Szybkie wdrożenie

```bash
# Zbuduj i wdróż
./build-and-deploy.sh

# Lub z własnym registry
REGISTRY=my-registry.io/my-project ./build-and-deploy.sh
```

### Ręczne wdrożenie

```bash
# Zbuduj obraz
docker build -t trace-validator:latest .

# Wdróż na klaster
kubectl apply -k kubernetes/
```

### Dostępne tryby wdrożenia

1. **Deployment** (domyślnie) - ciągłe monitorowanie z logami
   ```bash
   kubectl logs -f -n observability deployment/trace-validator
   ```

2. **CronJob** - walidacja co 5 minut
   ```bash
   # Odkomentuj w kustomization.yaml
   kubectl apply -k kubernetes/
   ```

3. **Job** - jednorazowa walidacja
   ```bash
   kubectl apply -f kubernetes/job-manual.yaml
   kubectl logs -f -n observability job/trace-validator-manual
   ```

## Konfiguracja

Konfiguracja przez ConfigMap (`kubernetes/configmap.yaml`):

| Zmienna | Opis | Domyślna wartość |
|---------|------|------------------|
| `TRACING_BACKEND_URL` | URL backendu | `http://tempo.observability.svc.cluster.local:3100` |
| `TRACING_BACKEND_TYPE` | Typ backendu (`tempo`/`jaeger`) | `tempo` |
| `TRACE_LIMIT` | Maksymalna liczba trace'ów do pobrania | `50` |
| `LOOKBACK_MINUTES` | Okres wsteczny w minutach | `30` |
| `VALIDATION_INTERVAL` | Interwał walidacji (tryb ciągły) | `60` |

## Przykładowy output

```
============================================================
TRACE VALIDATION REPORT
============================================================

Total traces analyzed: 25
Valid traces: 23
Invalid traces: 2
Validity rate: 92.0%

Services discovered: adservice, cartservice, checkoutservice, currencyservice,
emailservice, frontend, paymentservice, productcatalogservice, recommendationservice,
shippingservice

--- Service Coverage ---
  frontend: 25 traces
  cartservice: 20 traces
  productcatalogservice: 18 traces
  currencyservice: 15 traces

--- Context Propagation Matrix ---
  frontend -> cartservice: 45 spans
  frontend -> productcatalogservice: 38 spans
  frontend -> currencyservice: 30 spans
  checkoutservice -> paymentservice: 12 spans
  checkoutservice -> emailservice: 10 spans

--- Issues Summary ---
  [2x] Missing expected services in trace: emailservice, paymentservice

============================================================
```

## Interpretacja wyników

### Zdrowy system
- Validity rate: 95-100%
- Wszystkie oczekiwane serwisy widoczne w trace'ach
- Macierz propagacji pokazuje oczekiwane przepływy

### Problemy do zbadania
- **Brakujące serwisy** - instrumentacja nie działa lub serwis nie przekazuje kontekstu
- **Niski validity rate** - problemy z propagacją W3C Trace Context
- **Warnings o czasie** - możliwe problemy z synchronizacją zegarów (NTP)
- **Orphaned spans** - spany wskazujące na nieistniejących parentów
