#config.py
SMTP_SERVER = "smtp.gmail.com"
SMTP_PORT = port
SENDER_EMAIL = "email"   #desired mail of the sender on which the app is created 
SENDER_PASSWORD = "password"  #the app password for the same 

STATE_MAP = {
    'CA': 'California', 'NY': 'New York', 'PA': 'Pennsylvania', 'TX': 'Texas',
    'FL': 'Florida', 'IL': 'Illinois', 'OH': 'Ohio', 'GA': 'Georgia',
    'NC': 'North Carolina', 'MI': 'Michigan', 'NJ': 'New Jersey', 'VA': 'Virginia',
    'CO': 'Colorado', 'AZ': 'Arizona', 'WA': 'Washington', 'OR': 'Oregon', 'ID': 'Idaho'
}

TZ_OFFSETS = {
    'PT': -8, 'PST': -8, 'PDT': -7,
    'MST': -7, 'MDT': -6,
    'CT': -6, 'CST': -6, 'CDT': -5,
    'EST': -5, 'EDT': -4
}
