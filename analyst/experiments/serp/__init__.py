"""Does Google itself say a query wants a person or a tool? (issue #79)

For a labelled sample of queries this experiment takes the US Google result page
and the Google Ads keyword figures from DataForSEO and turns them into a few
signals: who holds the organic top 10 (freelance marketplaces and agencies, or
apps and generators), how many ads there are and what they sell, CPC and
competition. `report` compares the signals with the hand labels and with Jev.

Standard library only, so the offline test runs in the collector's CI.
"""
