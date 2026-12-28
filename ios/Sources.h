#import <UIKit/UIKit.h>

@interface Sources : NSObject
@property (nonatomic, copy) NSString *account;
@property (nonatomic, copy) void (^changed)(void);
- (void)chooseFolder:(UIViewController *)vc;
- (void)chooseAlbum:(UIViewController *)vc;
- (void)manage:(UIViewController *)vc;
- (void)scan:(void (^)(NSArray<NSDictionary *> *items, NSString *warning))done;
@end
