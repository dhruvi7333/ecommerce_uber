Store Status Scraper

A Python and Selenium tool that checks whether online stores are really open, compares that with their posted hours and emails a colour-coded Excel report.

Features
Detects live store status and flags stores that are closed during their posted hours
Spots deactivated stores, empty menus and ratings below 3.5
Groups stores by timezone (EST, MST, PT) using ZIP codes
Skips duplicate stores
Runs on a schedule and emails the report after each run
Tech Stack

Python · Selenium · Microsoft Excel

Setup
Install the dependencies:
bash
pip install -r requirements.txt
Add input.xlsx to the project folder with these exact column names:
Column	Description
website	Store page URL
zipcode	Store ZIP code
interval	Time between runs (whole number)
unit	minutes or hours
runs	Number of runs
email	Address that receives the report
Run the scraper:
bash
python main.py
Report Colours
Colour	Status	Meaning
White	Open	No action needed
Gold	Flagged	Closed during posted hours, needs review
Pink	Closed	Outside posted hours, as expected
Gray	Deactivated	Store page removed, cannot take orders
Blue	Menu Empty	Page loads but shows no items
Orange (rating cell)	Low Rating	Rating below 3.5

Each row also includes the store's address, phone, hours, rating, review count, tags and page link.

Author
Dhruvi Shah
