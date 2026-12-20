# Travelian Partner API: search

Server-to-server **search** of group fares, flights and hotels. It returns live results with your agency's selling prices in Pakistani rupees (PKR). It cannot price-check, hold, book or ticket.

Base URL: `https://api.travelian.pk/v1`

## Access

Travelian gives each partner a `client_id` and `client_secret`, the token address and the scopes for the products you are approved for. Your client is linked to one agency and sees exactly what that agency may sell; nothing in a request can change that. Keep the secret on your server only: never in a browser, a mobile app, source control or a log.

## 1. Get a token

OAuth 2.0 client credentials:

```bash
curl -s -X POST "https://<auth-domain>/oauth2/token" \
  -u "<client_id>:<client_secret>" \
  -H "Content-Type: application/x-www-form-urlencoded" \
  -d "grant_type=client_credentials" \
  --data-urlencode "scope=<flight-scope> <hotel-scope> <group-scope>"
```

```json
{"access_token": "<access-token>", "expires_in": 3600, "token_type": "Bearer"}
```

Ask only for the scopes you were given. Reuse the token until shortly before it expires; there is no refresh token. Send it on every call:

```
Authorization: Bearer <access-token>
```

## 2. Endpoints

| Method and path | Scope | What it does |
| --- | --- | --- |
| `POST /integrations/flights/search` | flights | Live flight fares |
| `POST /integrations/hotels/destinations` | hotels | Find a city or hotel by name |
| `POST /integrations/hotels/search` | hotels | Hotels with their room rates |
| `POST /integrations/hotels/rates` | hotels | One hotel's rates from your search |
| `GET /integrations/group-ticketing/inventory` | group | All group fares |
| `POST /integrations/group-ticketing/search` | group | Group fares by route or date |
| `GET /auth/integration` | group | Check your client and token |

Money is always an integer in paisa: `{"amount_minor": 4500000, "currency": "PKR"}` is Rs 45,000. Optional fields are left out when there is no value. Accept new fields you don't know.

### Flight search

```json
POST /integrations/flights/search
{"origin": "KHI", "destination": "LHE", "departure_date": "2030-01-10", "adults": 1, "children": 0, "infants": 0, "cabin": "economy"}
```

Round trip: add `return_date`. Multi-city: send `legs`, 2 to 4 of `{"origin", "destination", "departure_date"}`. `cabin` is `economy`, `premium_economy`, `business` or `first`. Only these fields are accepted.

```json
{
  "expires_at": "<time>",
  "status": "complete",
  "journeys": [{
    "direction": "outbound", "origin": "KHI", "destination": "LHE",
    "flights": [{
      "airline_code": "<code>", "airline_name": "<airline>", "flight_number": "<number>",
      "departure_local": "2030-01-10T08:00", "arrival_local": "2030-01-10T09:45", "duration_minutes": 105, "stops": 0,
      "stop_cities": [], "segments": [],
      "fares": [{
        "name": "<fare name>", "baggage": "7+20 kg", "refundable": true,
        "selling_price": {"amount_minor": 2500000, "currency": "PKR"},
        "total_price": {"amount_minor": 2500000, "currency": "PKR"},
        "passenger_prices": [{"type": "ADT", "count": 1, "selling_each": {"amount_minor": 2500000, "currency": "PKR"}}]
      }]
    }]
  }]
}
```

`selling_price` is per adult; `total_price` is for every traveler searched. Round-trip and multi-city searches can also return `itineraries`: flights sold together, with `fares` priced for the whole set (the flights' own `fares` are then empty). Read both `journeys` and `itineraries`. `status: "unavailable"` means no results could be fetched; `notice` says when some may be missing. Prices are not held: they can change at any time.

### Hotels

```json
POST /integrations/hotels/destinations
{"query": "Dubai"}
```

```json
{"destinations": [{"kind": "region", "id": 123, "name": "Dubai", "region_type": "City", "country_code": "AE"}]}
```

```json
POST /integrations/hotels/search
{"destination": "Dubai", "destination_kind": "region", "destination_id": 123, "check_in": "2030-01-10", "check_out": "2030-01-12",
 "rooms": [{"adults": 2, "children_ages": [6]}]}
```

`destination_kind` and `destination_id` are optional (take them from the destinations call; leave out `destination_id` if it gave none). At most 30 nights and 9 rooms.

```json
{
  "search_id": "<search-id>", "expires_at": "<time>", "status": "complete", "destination": "Dubai",
  "hotels": [{
    "id": "<hotel-id>", "name": "<hotel>", "star_rating": 4, "city": "Dubai", "country_code": "AE", "address": "<address>",
    "rates": [{
      "id": "<rate-id>", "room_type": "<room>", "board": "Room only", "nights": 2,
      "total": {"amount_minor": 5000000, "currency": "PKR"}, "per_night": {"amount_minor": 2500000, "currency": "PKR"},
      "cancellation": "free_until", "free_cancellation_until": "<time>"
    }]
  }]
}
```

`total` is the whole stay, all rooms. `cancellation` is `free_until`, `non_refundable` or `charges_apply`. No photos are returned.

```json
POST /integrations/hotels/rates
{"search_id": "<search-id>", "hotel_id": "<hotel-id>"}
```

Returns `{"expires_at", "check_in", "check_out", "hotel": {...}}`. A search lasts until its `expires_at` (10 minutes); only your latest 20 are kept, and a service restart drops them. On 404, search again.

### Group fares

```json
POST /integrations/group-ticketing/search
{"origin": "LHE", "destination": "RUH", "departure_date": "2030-01-10", "adults": 1, "children": 0, "infants": 0}
```

At least one of `origin`, `destination` or `departure_date`; at most 9 travelers.

```json
{"data": [{"id": "<group-id>", "sector": "LHE-RUH", "airline": "<airline>", "tickets": [{
  "id": "<ticket-id>", "departure_date": "2030-01-10", "flight_number": "<number>", "baggage_label": "7+20 kg",
  "selling_price": {"amount_minor": 9500000, "currency": "PKR"}, "party_total": {"amount_minor": 9500000, "currency": "PKR"},
  "fare_terms": {"refund": "Non-refundable", "notice": "<terms>"}
}]}]}
```

## 3. Errors

The body is `{"detail": "..."}` (a list of field errors for 422).

| Status | Meaning | What to do |
| --- | --- | --- |
| 401 | Token missing, wrong or expired | Get a new token |
| 403 | Scope not granted, client revoked, or agency not active | Contact Travelian; don't retry |
| 404 | Search expired or hotel not in it | Search again |
| 422 | Invalid or unknown request field, or destination not found | Fix the request |
| 429 | Over your request limit | Wait for the `Retry-After` seconds |
| 502 | Destinations couldn't be fetched | Retry later |
| 503 | Service not configured or temporarily unavailable | Retry later |

## 4. Limits

20 requests a minute for each client, all endpoints above together (`/auth/integration` not counted), unless Travelian tells you otherwise. A flight search can take up to about 30 seconds: set your timeout to at least 60. Search when a person asks; don't poll or crawl.
