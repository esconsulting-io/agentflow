# API Documentation

## Authentication

All API requests must include an authentication token in the header:

```
Authorization: Bearer <your-token>
```

## Endpoints

### Users

#### GET /users
Returns a list of all users.

**Parameters:**
- `limit` (optional): Maximum number of users to return (default: 10)
- `offset` (optional): Number of users to skip (default: 0)

**Response:**
```json
{
  "users": [
    {
      "id": "123",
      "name": "John Doe",
      "email": "john@example.com",
      "created_at": "2024-01-01T00:00:00Z"
    }
  ],
  "total": 1,
  "limit": 10,
  "offset": 0
}
```

#### POST /users
Creates a new user.

**Request Body:**
```json
{
  "name": "Jane Smith",
  "email": "jane@example.com"
}
```

**Response:**
```json
{
  "id": "124",
  "name": "Jane Smith",
  "email": "jane@example.com",
  "created_at": "2024-01-01T00:00:00Z"
}
```

### Products

#### GET /products
Returns a list of all products.

**Parameters:**
- `category` (optional): Filter by product category
- `price_min` (optional): Minimum price filter
- `price_max` (optional): Maximum price filter

**Response:**
```json
{
  "products": [
    {
      "id": "p123",
      "name": "Laptop",
      "price": 999.99,
      "category": "electronics",
      "in_stock": true
    }
  ]
}
```

## Error Handling

All errors return a JSON object with an error message:

```json
{
  "error": "Invalid authentication token",
  "code": 401
}
```

Common error codes:
- 400: Bad Request
- 401: Unauthorized
- 403: Forbidden
- 404: Not Found
- 500: Internal Server Error 