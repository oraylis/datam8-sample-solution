# Resolve the current customer once; joining the dimension again by business
# key would multiply each fact across the customer's SCD2 history.
business_function = spark.sql(f"""
SELECT COALESCE(d.CustomerSID, CAST(-1 AS BIGINT)) AS CustomerSID,
       COALESCE(int(date_format(h.ShipDate, 'yyyyMMdd')), 0) AS ShipDateID,
       CAST(SUM(h.TotalDue) AS DECIMAL(18,4)) AS TotalCosts
FROM {catalog.name}.stage.adventureworks_saleslt_salesorderheader h
LEFT JOIN {catalog.name}.curated.masterdata_customer_dimcustomer d
  ON h.CustomerID = d.CustomerID
 AND d.SourceSystem = 'AdventureWorks_US'
 AND d.__IsCurrent
GROUP BY COALESCE(d.CustomerSID, CAST(-1 AS BIGINT)),
         COALESCE(int(date_format(h.ShipDate, 'yyyyMMdd')), 0)
""")
