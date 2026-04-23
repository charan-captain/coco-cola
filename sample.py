# from ultralytics import YOLO
# model = YOLO("data/weights.pt")
# print(model.names)

from ultralytics import YOLO
from collections import defaultdict
import cv2

model = YOLO("data/capsmodel_22nd.pt")

results = model(
    "IMG-MNIM0Z59-QP36.jpg",
    conf=0.2,iou=0.1
)

class_counts = defaultdict(int)

for r in results:
    # Count classes
    for box in r.boxes:
        class_id = int(box.cls)
        class_name = model.names[class_id]
        class_counts[class_name] += 1

    # Get annotated image
    annotated_img = r.plot()   # draws boxes + labels

    # Save annotated image
    cv2.imwrite("annotated_output.png", annotated_img)

# Print class-wise counts
print("Class-wise counts:")
for cls, count in class_counts.items():
    print(f"{cls}: {count}")

print("Total detections:", sum(class_counts.values()))



