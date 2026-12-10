- **`A_SalesOrderItem` has `StorageLocation`.** `API_SALES_ORDER_SRV`
  publishes it (`Edm.String`, `MaxLength` 4), so a client that sends a storage
  location per item no longer gets a 400 for an unknown property. It is stored,
  returned on read and filterable, and a delivery made from the item takes it
  in place of the default `1710`.
