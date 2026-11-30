import os

from app import create_app

import utils.transport
import utils.session
app = create_app()


if __name__ == "__main__":
    port = int(os.getenv("PORT", app.config.get("PORT", 8080)))
    app.run(host="0.0.0.0", port=port, debug=app.config.get("DEBUG", False))
