# FinAnalyzer - Spending Tracker for PhonePe

Turn PhonePe payment screenshots into a clear picture of where your money goes, and hear about it when you spend too much.

## Live Demo

Visit the live application: [https://upi-finanalyzer.onrender.com/](https://upi-finanalyzer.onrender.com/)

## Try it without an account

Open `/demo`. It has six months of made-up payments and a sample group. Each visitor gets a private
in-memory copy, so the demo never reads or writes the real database, sends email or uses the Gemini quota.

## What it does

- **Scan before you pay**: scan a shop's UPI QR and see, before paying, whether it fits your budget, limits and coming bills,
  and whether you have paid that UPI ID before. PhonePe opens with the amount filled in. Press Paid afterwards to save it.
  The app never touches the money or the UPI PIN, and the camera picture stays on the device
- **Home**: totals, latest entries, this month against last month, savings goal and spending limits
- **Add receipts**: read up to 10 screenshots at once, check every field, then save. Fields that cannot be read stay blank
- **Categories that remember**: correct a payee once and later payments start with that category. No AI is used
- **Failed payments are caught**: a failed or pending receipt is pointed out, so it is not counted as money spent by accident
- **Real balance**: type what is in the account now, and later payments count on from it. Payments never added show as a gap
- **Savings**: note money moved to savings or taken out. It is never counted as spending, fills the monthly goal, and adds up in
  a total that does not reset
- **Not spent**: when a warning makes someone press Not now, the amount is added up. Paying the same person within a day
  takes it off again
- **Worth it?**: asks whether past payments were worth it, mostly the ones it is unsure about (active learning), learns what you regret with a small logistic regression, and
  warns you before a similar payment. It scores itself only on answers it had not seen, next to a simple guess
- **Do warnings help?**: an optional randomised test holds back half of those warnings and compares what was paid
- **Quick check**: type an amount and see if it fits your budget, without scanning first. Scan once in PhonePe, then share its
  receipt back and the name is filled in
- **One scan for personal QRs**: UPI apps must refuse links that pay a person, so the app redraws the scanned QR as a picture for
  PhonePe's scanner. The QR encoder is written from scratch and runs on the phone
- **Installs like an app**: home screen icon, full screen, shortcuts and a page for when there is no internet. On Android,
  receipts can be shared into it from another app
- **Duplicate protection**: the 12-digit UTR is read from each receipt, and a repeated payment needs a clear yes
- **Money map**: an interactive picture of the people and shops you pay. Coin size shows the amount, line width the number
  of payments. Drawn in SVG without a chart library
- **Plan**: finds rent, subscriptions and 28-day recharges from past entries, shows what is safe to spend today after
  bills and savings, and forecasts the end of the month. No salary is needed: with only payments to go on, it compares this
  month with the person's own usual month and says so
- **Notifications**: in the app, on a phone or computer (Web Push, even when the app is closed) and by email. Sent once per
  period at 80% and 100% of a limit, when savings are being spent, and at 25% above a usual month
- **Stats**: months, categories, most-paid names and a weekday by time-of-day map
- **Entries**: search, filter, edit, delete and download as CSV
- **Groups**: split a bill equally, by amount or by parts, also with people who have no account; see who owes whom, settle in few payments, and keep personal entries private unless a member shares them
- **Settings**: savings goal, daily to yearly limits, name, password, light or dark, delete all entries

The exact rules behind every feature are in the [guide](docs/README.md).

## Technology Stack

- **Backend**: Flask, Firestore, Firebase Auth (password reset), PBKDF2 password hashing
- **Receipt reading**: Tesseract, RapidOCR (ONNX) and optional Google Gemini. See "Receipt Reading Methods"
- **QR reading**: the browser's BarcodeDetector, or [jsQR](https://github.com/cozmo/jsQR) (Apache 2.0) where it is missing
- **Frontend**: Jinja2, plain CSS and JavaScript. The charts are written in HTML and CSS, without a chart library

### Deployment
- **Platform**: Render
- **Containerization**: Docker
- **CI/CD**: Automated deployment from GitHub

## Installation & Setup

### Prerequisites

- Python 3.8 or higher
- Tesseract OCR
- Firebase Project with Firestore and Authentication enabled
- Git
- Gmail account (for email notifications)

### Local Development Setup

#### 1. Clone the Repository

```bash
git clone https://github.com/VaishnaviVadla33/upi-finanalyzer.git
cd upi-finanalyzer
```

#### 2. Create Virtual Environment

```bash
# Windows
python -m venv venv
venv\Scripts\activate

# macOS/Linux
python3 -m venv venv
source venv/bin/activate
```

#### 3. Install Dependencies

```bash
pip install -r requirements.txt
```

#### 4. Install Tesseract OCR

**Windows:**
- Download installer from [UB-Mannheim Tesseract](https://github.com/UB-Mannheim/tesseract/wiki)
- Install to default location: `C:\Program Files\Tesseract-OCR\`
- Add to system PATH if not done automatically

**macOS:**
```bash
brew install tesseract
```

**Ubuntu/Debian:**
```bash
sudo apt-get update
sudo apt-get install tesseract-ocr
```

#### 5. Firebase Configuration

1. Create a new project at [Firebase Console](https://console.firebase.google.com/)
2. Enable **Authentication** (Email/Password provider)
3. Enable **Firestore Database** (Start in production mode)
4. Go to Project Settings > Service Accounts
5. Click "Generate New Private Key" and download the JSON file
6. Rename the file to `FIREBASE_CREDENTIALS.json` and place it in the project root

#### 6. Environment Variables

Create a `.env` file in the project root:

```env
# Firebase Admin SDK
FIREBASE_KEY_PATH=FIREBASE_CREDENTIALS.json

# Firebase Client Configuration (from Firebase Console > Project Settings > General)
FIREBASE_API_KEY=your_api_key_here
FIREBASE_AUTH_DOMAIN=your-project.firebaseapp.com
FIREBASE_DATABASE_URL=https://your-project-default-rtdb.firebaseio.com
FIREBASE_PROJECT_ID=your-project-id
FIREBASE_STORAGE_BUCKET=your-project.appspot.com
FIREBASE_MESSAGING_SENDER_ID=123456789012
FIREBASE_APP_ID=1:123456789012:web:abc123def456
FIREBASE_MEASUREMENT_ID=G-XXXXXXXXXX

# Email Configuration (Gmail SMTP)
SENDER_EMAIL=your-email@gmail.com
SENDER_APP_PASSWORD=your-16-char-app-password

# Optional: phone and computer notifications. Make one with: python push.py
VAPID_PRIVATE_KEY=your-generated-key
```

#### 7. Gmail App Password Setup

1. Enable 2-Factor Authentication on your Gmail account
2. Go to [Google Account Security](https://myaccount.google.com/security)
3. Navigate to "App passwords" under "Signing in to Google"
4. Generate a new app password for "Mail"
5. Copy the 16-character password to `SENDER_APP_PASSWORD` in `.env`

#### 8. Run the Application

```bash
python app.py
```

The application will be available at `http://localhost:5000`

## Docker Deployment

### Using Docker Compose

```bash
# Build and run
docker-compose up --build

# Run in detached mode
docker-compose up -d

# Stop containers
docker-compose down
```

### Using Docker Directly

```bash
# Build image
docker build -t finanalyzer .

# Run container
docker run -p 5000:5000 --env-file .env finanalyzer
```

## Deployment to Render

The application is configured for automatic deployment to Render.

### Steps:

1. Fork this repository to your GitHub account
2. Create a new Web Service on [Render](https://render.com/)
3. Connect your GitHub repository
4. Configure the following:
   - **Branch**: `deployment`
   - **Build Command**: (handled by Dockerfile)
   - **Start Command**: (handled by Dockerfile)
5. Add environment variables from your `.env` file
6. Add `FIREBASE_CREDENTIALS.json` as a secret file at path `/etc/secrets/FIREBASE_CREDENTIALS.json`
7. Deploy

The application will automatically redeploy on every push to the deployment branch.

## Project Structure

```
app.py               Routes, login, groups and email
split.py             Splitting bills, balances and settling them
ledger.py            Balances, monthly totals, goals and limits
payees.py            Remembered categories and duplicate checks
planner.py           Repeating bills, safe to spend and the forecast
notifications.py     Decides when spending deserves a notification
push.py              Sends notifications to browsers
demo_store.py        Demo data and the in-memory stand-in for Firestore
receipt_methods.py   Chooses how a receipt is read
receipt_ocr.py       Tesseract reader        neural_ocr.py   RapidOCR reader
gemini_ocr.py        Optional Google Gemini reader
templates/           base.html (signed in), simple_base.html (public), _parts.html (icons, feature list)
static/              css/main.css (theme), js/main.js (shared helpers and charts)
tests/               python -m unittest discover -s tests
```

## API Documentation

### Authentication Endpoints

- `POST /login` - User login
- `POST /register` - User registration
- `POST /api/forgot-password` - Request password reset
- `POST /reset-password` - Reset password with token
- `GET /logout` - User logout
- `GET /demo` - Open the demo
- `PUT /api/account` - Change name
- `PUT /api/account/password` - Change password
- `DELETE /api/account/entries` - Delete all entries, the goal and limits

### Transaction Endpoints

- `POST /api/upload` - Upload and process receipt image
- `POST /api/save-transaction` - Save single transaction
- `POST /api/save-transactions-bulk` - Save multiple transactions
- `POST /api/check-entries` - Suggest categories and find payments already added
- `PUT /api/category-rules` - Remember or forget a payee's category
- `GET /api/plan` - Repeating bills, safe to spend and the forecast
- `PUT /api/bills` - Mark a repeating payment as not a bill, or bring it back
- `GET /api/transactions` - Get all user transactions
- `PUT /api/transaction/<id>` - Update transaction
- `DELETE /api/transaction/<id>` - Delete transaction

### Dashboard Endpoints

- `GET /api/dashboard-data` - Get dashboard summary
- `GET /api/dashboard-alerts` - Get active alerts and savings progress
- `GET /api/notifications` - List notifications. `POST /read` marks them read, `POST /test` sends a test
- `POST /api/notifications/devices` - Turn on this browser (`DELETE` turns it off)
- `PUT /api/user-settings/notify` - Choose which notifications to get, and email

### Group Endpoints

- `GET /api/groups` - Get all user groups
- `POST /api/create-group` - Create new group
- `GET /api/group/<id>` - Get group details
- `PUT /api/group/<id>/settings` - Update group settings
- `POST /api/join-group` - Join group with invite code
- `POST /api/group/<id>/leave` - Leave group
- `POST /api/group/<id>/member/<email>/approve` - Approve someone who asked to join
- `DELETE /api/group/<id>/member/<email>` - Remove member
- `GET /api/group/<id>/money` - Shared expenses, balances and the payments that settle them
- `POST /api/group/<id>/expenses` - Add a shared expense (`PUT` or `DELETE` on `/expenses/<expense_id>` to change it)
- `POST /api/group/<id>/repaid` - Record that one person paid another back
- `POST /api/group/<id>/remind` - Remind someone who owes you, once a day
- `POST /api/group/<id>/guests` - Add a person by name (`/guests/<guest>/link` moves their expenses to an account)
- `PUT /api/group/<id>/share-entries` - Choose if this group may see all your own entries
- `GET /api/group-analytics/<id>` - Entries of the members who chose to share them
- `GET /join/<code>` - Invite link

### Settings Endpoints

- `GET /api/user-settings` - Get user settings
- `PUT /api/user-settings/savings-goal` - Update savings goal
- `POST /api/user-settings/spending-alerts` - Add spending alert
- `DELETE /api/user-settings/spending-alerts/<id>` - Delete alert
- `PUT /api/user-settings/spending-alerts/<id>/toggle` - Toggle alert

## Receipt Reading Methods

| Method | How it works | Image leaves the server? |
|---|---|---|
| Automatic | Starts fast and moves to a stronger method only when a field is missing | Only to Gemini, and only if you tick the box |
| Fast | Tesseract plus layout rules | No |
| Neural network | RapidOCR (`pip install -r requirements-ml.txt`) | No |
| Double check | Runs both and leaves a field blank if they disagree | No |
| Cloud AI | Google Gemini (set `GEMINI_API_KEY`, optional `GEMINI_MODEL`) | Yes, only if you tick the box |

Google's terms say not to submit personal information with an unpaid Gemini key. Use a key with billing
enabled for real receipts. To test safely, create a made-up one: `python tests/make_sample_receipt.py`.

## OCR Processing Details

### Supported UPI Apps
- PhonePe

### Extraction Capabilities
- Transaction amount with rupee symbol normalization
- Payee/Payer name with intelligent cleaning
- Transaction date and time
- Payment type (Credit/Debit)
- Automatic category detection

### Preprocessing Pipeline
1. Image conversion to grayscale
2. Contrast enhancement
3. Noise reduction
4. Text extraction with Tesseract
5. Rupee symbol normalization (handles OCR misreads)
6. Context-aware amount extraction
7. Name cleaning (removes emojis, artifacts, phone numbers)
8. Category classification based on keywords

## Troubleshooting

### Common Issues

**Issue**: Tesseract not found error
**Solution**: Ensure Tesseract is installed and added to system PATH

**Issue**: Firebase connection failed
**Solution**: Verify `FIREBASE_CREDENTIALS.json` is in the correct location and contains valid credentials

**Issue**: OCR extraction inaccurate
**Solution**: Ensure receipt images are clear, well-lit, and not blurry. Supported formats: PNG, JPG, WEBP

**Issue**: Email notifications not working
**Solution**: Verify Gmail app password is correct and 2FA is enabled on your Google account

**Issue**: Port 5000 already in use
**Solution**: Change the port in `app.py` or stop the process using port 5000

### Debug Mode

Enable debug logging by setting `debug=True` in `app.py`:

```python
if __name__ == '__main__':
    app.run(debug=True, port=5000)
```

## Performance Optimization

- Transaction data is cached for faster dashboard loading
- Firestore queries are optimized with proper indexing
- Images are processed asynchronously to prevent blocking
- Static assets are minified for production
- Database queries use field filters for efficiency

## Security Best Practices

- All sensitive data is stored in environment variables
- Firebase credentials are never committed to version control
- Passwords are hashed using PBKDF2 with salt
- Session tokens expire after inactivity
- Input validation on all user-submitted data
- HTTPS enforced in production
- CORS configured for API endpoints

## Contributing

We welcome contributions to FinAnalyzer!
