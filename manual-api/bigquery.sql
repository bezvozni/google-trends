SELECT DISTINCT term, rank, country_code, region_name, refresh_date
FROM `bigquery-public-data.google_trends.international_top_terms`
WHERE refresh_date = DATE_SUB(CURRENT_DATE(), INTERVAL 1 DAY)
  AND country_code = 'CA'
  AND region_name = 'Alberta'
ORDER BY rank
LIMIT 25
