# Apify base image with Python + Playwright Chromium preinstalled.
# This image is maintained by Apify and includes residential-proxy-aware
# defaults. We just layer our requirements on top.
FROM apify/actor-python-playwright:3.11

# Copy only the dependency manifest first so Docker can cache the install layer.
COPY requirements.txt ./
RUN echo "Python version:" && python --version \
 && pip install --no-cache-dir --upgrade pip \
 && pip install --no-cache-dir -r requirements.txt

# Now copy the source.
COPY src ./src
COPY .actor ./.actor

CMD ["python", "-m", "src.main"]
